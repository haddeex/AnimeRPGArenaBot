import os, json, hmac, hashlib, urllib.parse, secrets, datetime, random
from typing import Optional
from pathlib import Path
import httpx
from fastapi import FastAPI, HTTPException, Header, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, text, inspect

BOT_TOKEN=os.getenv("BOT_TOKEN","")
BOT_USERNAME=os.getenv("BOT_USERNAME","")
WEBAPP_URL=os.getenv("WEBAPP_URL","")
ADMIN_SECRET=os.getenv("ADMIN_SECRET","")
WEBHOOK_SECRET=os.getenv("WEBHOOK_SECRET","")
DATABASE_URL=os.getenv("DATABASE_URL","sqlite:///./dev.db")
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL=DATABASE_URL.replace("postgres://","postgresql://",1)
if DATABASE_URL.startswith("postgresql://") and "psycopg" not in DATABASE_URL:
    DATABASE_URL=DATABASE_URL.replace("postgresql://","postgresql+psycopg://",1)
engine=create_engine(DATABASE_URL, pool_pre_ping=True, future=True)
app=FastAPI(title="Anime RPG Arena")

def lock_suffix():
    """Use row locks on PostgreSQL; SQLite does not support FOR UPDATE."""
    return " FOR UPDATE" if engine.dialect.name == "postgresql" else ""

def now(): return datetime.datetime.now(datetime.timezone.utc)
def level_for_xp(xp): return min(50,1+int(xp)//100)

def init_db():
    with engine.begin() as c:
        c.execute(text("""CREATE TABLE IF NOT EXISTS players(
          tg_id BIGINT PRIMARY KEY, username TEXT NOT NULL DEFAULT '', first_name TEXT NOT NULL DEFAULT 'Player',
          coins INTEGER NOT NULL DEFAULT 100, xp INTEGER NOT NULL DEFAULT 0, level INTEGER NOT NULL DEFAULT 1,
          wins INTEGER NOT NULL DEFAULT 0, last_daily DATE, created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)"""))
        c.execute(text("""CREATE TABLE IF NOT EXISTS missions(
          id INTEGER PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL, reward INTEGER NOT NULL,
          target INTEGER NOT NULL DEFAULT 1, active BOOLEAN NOT NULL DEFAULT TRUE)"""))
        c.execute(text("""CREATE TABLE IF NOT EXISTS player_missions(
          tg_id BIGINT NOT NULL, mission_id INTEGER NOT NULL, progress INTEGER NOT NULL DEFAULT 0,
          claimed BOOLEAN NOT NULL DEFAULT FALSE, PRIMARY KEY(tg_id,mission_id))"""))
        c.execute(text("""CREATE TABLE IF NOT EXISTS battles(
          id TEXT PRIMARY KEY, player1 BIGINT NOT NULL, player2 BIGINT NOT NULL,
          state TEXT NOT NULL, turn BIGINT NOT NULL, hp1 INTEGER NOT NULL DEFAULT 100,
          hp2 INTEGER NOT NULL DEFAULT 100, energy1 INTEGER NOT NULL DEFAULT 0,
          energy2 INTEGER NOT NULL DEFAULT 0, log TEXT NOT NULL DEFAULT '[]',
          winner BIGINT, created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)"""))
        c.execute(text("""CREATE TABLE IF NOT EXISTS battle_invites(
          id TEXT PRIMARY KEY, from_id BIGINT NOT NULL, to_id BIGINT NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending', created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)"""))
        c.execute(text("""INSERT INTO missions(id,title,description,reward,target,active)
          VALUES (1,'First Steps','Open the game dashboard',20,1,TRUE),
                 (2,'Training Day','Play your first battle',50,1,TRUE),
                 (3,'Rising Fighter','Win a battle',100,1,TRUE)
          ON CONFLICT (id) DO NOTHING"""))
        # Safe additive migrations for existing installations.
        additions={
          "players":{"gems":"INTEGER NOT NULL DEFAULT 0","is_banned":"BOOLEAN NOT NULL DEFAULT FALSE",
                     "ban_reason":"TEXT NOT NULL DEFAULT ''","ban_until":"TIMESTAMP"},
          "missions":{"mission_type":"TEXT NOT NULL DEFAULT 'daily'","reward_gems":"INTEGER NOT NULL DEFAULT 0",
                      "reward_xp":"INTEGER NOT NULL DEFAULT 20"}
        }
        insp=inspect(c)
        for table, cols in additions.items():
            existing={x["name"] for x in insp.get_columns(table)}
            for col, definition in cols.items():
                if col not in existing:
                    c.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {definition}"))
        c.execute(text("""CREATE TABLE IF NOT EXISTS characters(
          character_key TEXT PRIMARY KEY, name TEXT NOT NULL, rarity TEXT NOT NULL DEFAULT 'Common',
          element TEXT NOT NULL DEFAULT 'Neutral', power INTEGER NOT NULL DEFAULT 100,
          skill TEXT NOT NULL DEFAULT 'Basic Strike', image_url TEXT NOT NULL DEFAULT '',
          active BOOLEAN NOT NULL DEFAULT TRUE, created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)"""))
        c.execute(text("""CREATE TABLE IF NOT EXISTS player_characters(
          tg_id BIGINT NOT NULL, character_key TEXT NOT NULL, level INTEGER NOT NULL DEFAULT 1,
          PRIMARY KEY(tg_id,character_key))"""))
        c.execute(text("""CREATE TABLE IF NOT EXISTS claim_codes(
          code TEXT PRIMARY KEY, code_type TEXT NOT NULL, assigned_tg_id BIGINT,
          coins INTEGER NOT NULL DEFAULT 0, gems INTEGER NOT NULL DEFAULT 0, xp INTEGER NOT NULL DEFAULT 0,
          item_reward TEXT NOT NULL DEFAULT '', starts_at TIMESTAMP, expires_at TIMESTAMP,
          max_claims INTEGER NOT NULL DEFAULT 0, claims_count INTEGER NOT NULL DEFAULT 0,
          active BOOLEAN NOT NULL DEFAULT TRUE, created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)"""))
        c.execute(text("""CREATE TABLE IF NOT EXISTS code_claims(
          code TEXT NOT NULL, tg_id BIGINT NOT NULL, claimed_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
          PRIMARY KEY(code,tg_id))"""))
        c.execute(text("""CREATE TABLE IF NOT EXISTS admin_logs(
          id TEXT PRIMARY KEY, action TEXT NOT NULL, target TEXT NOT NULL DEFAULT '',
          details TEXT NOT NULL DEFAULT '', created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)"""))
init_db()

def verify_init_data(init_data: str):
    if not BOT_TOKEN: raise HTTPException(503,"Bot token is not configured")
    try: params=dict(urllib.parse.parse_qsl(init_data,keep_blank_values=True))
    except Exception: raise HTTPException(401,"Invalid Telegram initData")
    received=params.pop("hash",None)
    if not received: raise HTTPException(401,"Missing Telegram hash")
    data_check="\n".join(f"{k}={v}" for k,v in sorted(params.items()))
    secret=hmac.new(b"WebAppData",BOT_TOKEN.encode(),hashlib.sha256).digest()
    calculated=hmac.new(secret,data_check.encode(),hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated,received): raise HTTPException(401,"Telegram authentication failed")
    auth_date=int(params.get("auth_date","0"))
    if int(now().timestamp())-auth_date>86400 or auth_date>int(now().timestamp())+60:
        raise HTTPException(401,"Telegram session expired; reopen the Mini App")
    try: return json.loads(params["user"])
    except Exception: raise HTTPException(401,"Telegram user data missing")

def player_from_init(init_data):
    u=verify_init_data(init_data); uid=int(u["id"])
    with engine.begin() as c:
        c.execute(text("""INSERT INTO players(tg_id,username,first_name) VALUES(:id,:u,:f)
          ON CONFLICT(tg_id) DO UPDATE SET username=EXCLUDED.username,first_name=EXCLUDED.first_name"""),
          {"id":uid,"u":u.get("username",""),"f":u.get("first_name","Player")})
        p=c.execute(text("SELECT * FROM players WHERE tg_id=:id"),{"id":uid}).mappings().one()
    return dict(p)

def require_player(init_data):
    if not init_data: raise HTTPException(401,"Open this app inside Telegram")
    p=player_from_init(init_data)
    if p.get("is_banned"):
        until=p.get("ban_until")
        if until and until.replace(tzinfo=datetime.timezone.utc) <= now():
            with engine.begin() as c:
                c.execute(text("UPDATE players SET is_banned=FALSE,ban_reason='',ban_until=NULL WHERE tg_id=:u"),{"u":p["tg_id"]})
            p=get_player(p["tg_id"])
        else:
            raise HTTPException(403,"Account restricted: "+(p.get("ban_reason") or "Contact game admin"))
    return p

def get_player(uid):
    with engine.connect() as c:
        p=c.execute(text("SELECT * FROM players WHERE tg_id=:id"),{"id":uid}).mappings().first()
    if not p: raise HTTPException(404,"Player not found")
    return dict(p)

def update_mission(uid, mid, amount=1):
    with engine.begin() as c:
        c.execute(text("""INSERT INTO player_missions(tg_id,mission_id,progress) VALUES(:u,:m,:a)
          ON CONFLICT(tg_id,mission_id) DO UPDATE SET progress=player_missions.progress+:a"""),
          {"u":uid,"m":mid,"a":amount})

class AuthBody(BaseModel): initData:str
class InviteBody(BaseModel): initData:str; friend_username:str
class InviteAction(BaseModel): initData:str; invite_id:str
class BattleAction(BaseModel): initData:str; battle_id:str; action:str
class ClaimBody(BaseModel): initData:str; mission_id:int
class DailyBody(BaseModel): initData:str
class RedeemBody(BaseModel): initData:str; code:str
class AdminAdjust(BaseModel): tg_id:int; coins:int=0; gems:int=0
class AdminBan(BaseModel): tg_id:int; banned:bool; reason:str=""; hours:int=0
class CharacterInput(BaseModel):
    character_key:str; name:str; rarity:str="Common"; element:str="Neutral"
    power:int=100; skill:str="Basic Strike"; image_url:str=""; active:bool=True
class MissionInput(BaseModel):
    title:str; description:str=""; mission_type:str="daily"; reward:int=0
    reward_gems:int=0; reward_xp:int=20; target:int=1; active:bool=True
class CodeInput(BaseModel):
    code:str; code_type:str="common"; assigned_tg_id:Optional[int]=None
    coins:int=0; gems:int=0; xp:int=0; item_reward:str=""
    starts_at:Optional[str]=None; expires_at:Optional[str]=None; max_claims:int=0

# Support either app/static (recommended) or static at the repository root.
BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "app" / "static"
if not STATIC_DIR.is_dir():
    STATIC_DIR = BASE_DIR / "static"
if not STATIC_DIR.is_dir():
    STATIC_DIR = BASE_DIR / "app" / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)

@app.get("/", response_class=HTMLResponse)
def home():
    index_file = STATIC_DIR / "index.html"
    if not index_file.is_file():
        return HTMLResponse(
            "<h2>Anime RPG Arena API is running</h2>"
            "<p>Frontend file missing. Upload index.html into app/static/ "
            "or static/ in your GitHub repository.</p>"
        )
    return HTMLResponse(index_file.read_text(encoding="utf-8"))

@app.get("/health")
def health():
    return {"ok": True, "app": "Anime RPG Arena"}

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

@app.post("/api/bootstrap")
def bootstrap(b:AuthBody):
    p=require_player(b.initData)
    with engine.connect() as c:
        missions=c.execute(text("""SELECT m.id,m.title,m.description,m.reward,m.reward_gems,m.reward_xp,m.target,m.active,m.mission_type,
          COALESCE(pm.progress,0) progress,COALESCE(pm.claimed,FALSE) claimed
          FROM missions m LEFT JOIN player_missions pm ON pm.mission_id=m.id AND pm.tg_id=:u
          WHERE m.active=TRUE ORDER BY m.id"""),{"u":p["tg_id"]}).mappings().all()
        top=c.execute(text("SELECT first_name,level,xp,wins FROM players WHERE is_banned=FALSE ORDER BY wins DESC,xp DESC LIMIT 10")).mappings().all()
    return {"player":get_player(p["tg_id"]),"missions":[dict(x) for x in missions],
            "leaderboard":[dict(x) for x in top],"bot_username":BOT_USERNAME}

@app.post("/api/daily")
def daily(b:DailyBody):
    p=require_player(b.initData); uid=p["tg_id"]; today=now().date()
    with engine.begin() as c:
        row=c.execute(text("SELECT last_daily FROM players WHERE tg_id=:u"),{"u":uid}).mappings().one()
        if row["last_daily"]==today: raise HTTPException(400,"Daily reward already claimed. Come back tomorrow.")
        c.execute(text("UPDATE players SET coins=coins+50,xp=xp+10,level=:lv,last_daily=:d WHERE tg_id=:u"),
                  {"lv":level_for_xp(p["xp"]+10),"d":today,"u":uid})
    return {"ok":True,"message":"Daily reward claimed: +50 coins and +10 XP","player":get_player(uid)}

@app.post("/api/claim")
def claim(b:ClaimBody):
    p=require_player(b.initData); uid=p["tg_id"]
    with engine.begin() as c:
        row=c.execute(text("""SELECT m.reward,m.reward_gems,m.reward_xp,m.target,COALESCE(pm.progress,0) progress,COALESCE(pm.claimed,FALSE) claimed
          FROM missions m LEFT JOIN player_missions pm ON pm.mission_id=m.id AND pm.tg_id=:u
          WHERE m.id=:m AND m.active=TRUE"""),{"u":uid,"m":b.mission_id}).mappings().first()
        if not row: raise HTTPException(404,"Mission not found")
        if row["claimed"]: raise HTTPException(400,"Reward already claimed")
        if row["progress"]<row["target"]: raise HTTPException(400,"Mission not completed yet")
        c.execute(text("""INSERT INTO player_missions(tg_id,mission_id,progress,claimed) VALUES(:u,:m,:p,TRUE)
          ON CONFLICT(tg_id,mission_id) DO UPDATE SET claimed=TRUE"""),{"u":uid,"m":b.mission_id,"p":row["progress"]})
        newxp=p["xp"]+row["reward_xp"]
        c.execute(text("UPDATE players SET coins=coins+:r,gems=gems+:g,xp=xp+:x,level=:lv WHERE tg_id=:u"),
          {"r":row["reward"],"g":row["reward_gems"],"x":row["reward_xp"],"lv":level_for_xp(newxp),"u":uid})
    return {"ok":True,"player":get_player(uid)}

@app.post("/api/redeem")
def redeem(b:RedeemBody):
    p=require_player(b.initData); uid=p["tg_id"]; code=b.code.strip().upper()
    if not code: raise HTTPException(400,"Enter a claim code")
    with engine.begin() as c:
        row=c.execute(text("SELECT * FROM claim_codes WHERE code=:code AND active=TRUE" + lock_suffix()),{"code":code}).mappings().first()
        if not row: raise HTTPException(404,"Invalid or inactive code")
        current=now()
        starts=row["starts_at"]; expires=row["expires_at"]
        if starts and starts.replace(tzinfo=datetime.timezone.utc)>current: raise HTTPException(400,"This code is not active yet")
        if expires and expires.replace(tzinfo=datetime.timezone.utc)<current: raise HTTPException(400,"This code has expired")
        if row["code_type"]=="unique" and row["assigned_tg_id"]!=uid: raise HTTPException(403,"This personal code belongs to another player")
        if row["max_claims"] and row["claims_count"]>=row["max_claims"]: raise HTTPException(400,"Code claim limit reached")
        already=c.execute(text("SELECT 1 FROM code_claims WHERE code=:c AND tg_id=:u"),{"c":code,"u":uid}).first()
        if already: raise HTTPException(400,"You have already claimed this code")
        c.execute(text("INSERT INTO code_claims(code,tg_id) VALUES(:c,:u)"),{"c":code,"u":uid})
        c.execute(text("UPDATE claim_codes SET claims_count=claims_count+1 WHERE code=:c"),{"c":code})
        newxp=p["xp"]+row["xp"]
        c.execute(text("UPDATE players SET coins=coins+:co,gems=gems+:ge,xp=xp+:xp,level=:lv WHERE tg_id=:u"),
          {"co":row["coins"],"ge":row["gems"],"xp":row["xp"],"lv":level_for_xp(newxp),"u":uid})
    return {"ok":True,"message":f"Code claimed! +{row['coins']} coins, +{row['gems']} gems, +{row['xp']} XP. {row['item_reward']}",
            "player":get_player(uid)}

@app.post("/api/characters")
def characters(b:AuthBody):
    p=require_player(b.initData)
    with engine.connect() as c:
        rows=c.execute(text("""SELECT ch.*,COALESCE(pc.level,0) owned_level FROM characters ch
          LEFT JOIN player_characters pc ON pc.character_key=ch.character_key AND pc.tg_id=:u
          WHERE ch.active=TRUE ORDER BY ch.power DESC"""),{"u":p["tg_id"]}).mappings().all()
    return {"characters":[dict(x) for x in rows]}

@app.post("/api/invite")
def invite(b:InviteBody):
    p=require_player(b.initData); name=b.friend_username.strip().lstrip("@")
    if not name: raise HTTPException(400,"Enter a friend's Telegram username")
    with engine.connect() as c:
        friend=c.execute(text("SELECT tg_id,first_name FROM players WHERE lower(username)=lower(:n) AND is_banned=FALSE"),{"n":name}).mappings().first()
    if not friend: raise HTTPException(404,"Friend must open this game once before they can be challenged.")
    if friend["tg_id"]==p["tg_id"]: raise HTTPException(400,"You cannot challenge yourself")
    iid=secrets.token_urlsafe(9)
    with engine.begin() as c:
        c.execute(text("INSERT INTO battle_invites(id,from_id,to_id) VALUES(:i,:f,:t)"),{"i":iid,"f":p["tg_id"],"t":friend["tg_id"]})
    notify_user(friend["tg_id"],f"⚔️ {p['first_name']} challenged you! Open the game and check Friend Challenges.")
    return {"ok":True,"message":"Challenge sent","invite_id":iid}

def notify_user(uid,message):
    if not BOT_TOKEN:return
    try:httpx.post(f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",json={"chat_id":uid,"text":message},timeout=8)
    except Exception:pass

@app.post("/api/invites")
def invites(b:AuthBody):
    p=require_player(b.initData)
    with engine.connect() as c:
        rows=c.execute(text("""SELECT i.id,i.status,i.created_at,p.first_name,p.username,p.tg_id
          FROM battle_invites i JOIN players p ON p.tg_id=i.from_id
          WHERE i.to_id=:u AND i.status='pending' ORDER BY i.created_at DESC"""),{"u":p["tg_id"]}).mappings().all()
    return {"invites":[dict(r) for r in rows]}

@app.post("/api/accept")
def accept(b:InviteAction):
    p=require_player(b.initData);uid=p["tg_id"];bid=secrets.token_urlsafe(10)
    with engine.begin() as c:
        inv=c.execute(text("SELECT * FROM battle_invites WHERE id=:i AND to_id=:u AND status='pending'" + lock_suffix()),{"i":b.invite_id,"u":uid}).mappings().first()
        if not inv:raise HTTPException(404,"Challenge not found")
        c.execute(text("UPDATE battle_invites SET status='accepted' WHERE id=:i"),{"i":b.invite_id})
        c.execute(text("INSERT INTO battles(id,player1,player2,state,turn) VALUES(:id,:p1,:p2,'active',:p1)"),{"id":bid,"p1":inv["from_id"],"p2":uid})
    notify_user(inv["from_id"],"✅ Your challenge was accepted. Battle is ready!")
    return {"ok":True,"battle_id":bid}

@app.post("/api/battles")
def battles(b:AuthBody):
    p=require_player(b.initData)
    with engine.connect() as c:
        rows=c.execute(text("""SELECT id,player1,player2,state,turn,hp1,hp2,winner FROM battles
          WHERE (player1=:u OR player2=:u) ORDER BY created_at DESC LIMIT 20"""),{"u":p["tg_id"]}).mappings().all()
    return {"battles":[dict(r) for r in rows]}

def random_damage(a,b):return random.randint(a,b)
def battle_state(bid,uid):
    with engine.connect() as c:
        r=c.execute(text("SELECT * FROM battles WHERE id=:id"),{"id":bid}).mappings().one()
        opponent=r["player2"] if uid==r["player1"] else r["player1"]
        op=c.execute(text("SELECT first_name,username,level FROM players WHERE tg_id=:u"),{"u":opponent}).mappings().one()
    return {"id":bid,"state":r["state"],"my_turn":r["turn"]==uid,"player1":r["player1"],"player2":r["player2"],
      "hp1":r["hp1"],"hp2":r["hp2"],"energy1":r["energy1"],"energy2":r["energy2"],"winner":r["winner"],
      "log":json.loads(r["log"] or "[]"),"opponent":dict(op)}

@app.post("/api/battle/action")
def battle_action(b:BattleAction):
    p=require_player(b.initData);uid=p["tg_id"]
    if b.action not in ("attack","guard","special"):raise HTTPException(400,"Invalid action")
    with engine.begin() as c:
        row=c.execute(text("SELECT * FROM battles WHERE id=:id" + lock_suffix()),{"id":b.battle_id}).mappings().first()
        if not row:raise HTTPException(404,"Battle not found")
        if row["state"]!="active":raise HTTPException(400,"Battle has ended")
        if uid not in (row["player1"],row["player2"]):raise HTTPException(403,"Not your battle")
        if row["turn"]!=uid:raise HTTPException(400,"Wait for your opponent's turn")
        is1=uid==row["player1"];myhp=row["hp1"] if is1 else row["hp2"];opphp=row["hp2"] if is1 else row["hp1"]
        myenergy=row["energy1"] if is1 else row["energy2"];oppenergy=row["energy2"] if is1 else row["energy1"]
        log=json.loads(row["log"] or "[]")
        if b.action=="attack":
            dmg=random_damage(14,22);opphp=max(0,opphp-dmg);myenergy=min(100,myenergy+25);actiontext=f"Strike deals {dmg} damage."
        elif b.action=="guard":
            myenergy=min(100,myenergy+40);actiontext="Guard stance: energy +40."
        else:
            if myenergy<60:raise HTTPException(400,"Need 60 energy for special attack")
            dmg=random_damage(32,45);opphp=max(0,opphp-dmg);myenergy-=60;actiontext=f"ULTIMATE deals {dmg} damage!"
        log.append({"by":uid,"action":b.action,"text":actiontext,"at":now().isoformat()})
        winner=uid if opphp<=0 else None;state="finished" if winner else "active"
        nextturn=uid if winner else (row["player2"] if is1 else row["player1"])
        if is1:
            c.execute(text("UPDATE battles SET hp1=:h1,hp2=:h2,energy1=:e1,energy2=:e2,turn=:t,log=:l,state=:s,winner=:w WHERE id=:id"),
              {"h1":myhp,"h2":opphp,"e1":myenergy,"e2":oppenergy,"t":nextturn,"l":json.dumps(log),"s":state,"w":winner,"id":b.battle_id})
        else:
            c.execute(text("UPDATE battles SET hp2=:h1,hp1=:h2,energy2=:e1,energy1=:e2,turn=:t,log=:l,state=:s,winner=:w WHERE id=:id"),
              {"h1":myhp,"h2":opphp,"e1":myenergy,"e2":oppenergy,"t":nextturn,"l":json.dumps(log),"s":state,"w":winner,"id":b.battle_id})
        if winner:
            freshxp=c.execute(text("SELECT xp FROM players WHERE tg_id=:u"),{"u":uid}).scalar()
            c.execute(text("UPDATE players SET wins=wins+1,coins=coins+100,xp=xp+50,level=:lv WHERE tg_id=:u"),{"lv":level_for_xp(freshxp+50),"u":uid})
            loser=row["player2"] if is1 else row["player1"]
            c.execute(text("UPDATE players SET coins=coins+20 WHERE tg_id=:u"),{"u":loser})
            c.execute(text("""INSERT INTO player_missions(tg_id,mission_id,progress) VALUES(:u,2,1)
              ON CONFLICT(tg_id,mission_id) DO UPDATE SET progress=player_missions.progress+1"""),{"u":uid})
            c.execute(text("""INSERT INTO player_missions(tg_id,mission_id,progress) VALUES(:u,3,1)
              ON CONFLICT(tg_id,mission_id) DO UPDATE SET progress=player_missions.progress+1"""),{"u":uid})
    return battle_state(b.battle_id,uid)

@app.post("/api/battle/state")
def battle_get(b:BattleAction):
    p=require_player(b.initData)
    with engine.connect() as c:r=c.execute(text("SELECT player1,player2 FROM battles WHERE id=:id"),{"id":b.battle_id}).first()
    if not r or p["tg_id"] not in r:raise HTTPException(404,"Battle not found")
    return battle_state(b.battle_id,p["tg_id"])

@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    admin_file = STATIC_DIR / "admin.html"
    if not admin_file.is_file():
        return HTMLResponse("<h2>Admin panel file missing</h2><p>Upload admin.html into the static folder.</p>", status_code=404)
    return HTMLResponse(admin_file.read_text(encoding="utf-8"))

def admin_check(secret):
    if not ADMIN_SECRET or not hmac.compare_digest(secret or "",ADMIN_SECRET):raise HTTPException(403,"Admin access denied")
def log_admin(c,action,target="",details=""):
    c.execute(text("INSERT INTO admin_logs(id,action,target,details) VALUES(:id,:a,:t,:d)"),
      {"id":secrets.token_hex(8),"a":action,"t":str(target),"d":details[:1000]})

@app.post("/api/admin/overview")
def admin_overview(request:Request,x_admin_secret:Optional[str]=Header(None)):
    admin_check(x_admin_secret)
    with engine.connect() as c:
        return {"users":c.execute(text("SELECT COUNT(*) FROM players")).scalar(),
          "battles":c.execute(text("SELECT COUNT(*) FROM battles")).scalar(),
          "coins":c.execute(text("SELECT COALESCE(SUM(coins),0) FROM players")).scalar(),
          "gems":c.execute(text("SELECT COALESCE(SUM(gems),0) FROM players")).scalar(),
          "banned":c.execute(text("SELECT COUNT(*) FROM players WHERE is_banned=TRUE")).scalar(),
          "characters":c.execute(text("SELECT COUNT(*) FROM characters")).scalar(),
          "missions":c.execute(text("SELECT COUNT(*) FROM missions WHERE active=TRUE")).scalar(),
          "codes":c.execute(text("SELECT COUNT(*) FROM claim_codes WHERE active=TRUE")).scalar()}

@app.post("/api/admin/players")
def admin_players(request:Request,x_admin_secret:Optional[str]=Header(None)):
    admin_check(x_admin_secret)
    with engine.connect() as c:
        rows=c.execute(text("""SELECT tg_id,username,first_name,coins,gems,xp,level,wins,is_banned,ban_reason,ban_until
          FROM players ORDER BY created_at DESC LIMIT 200""")).mappings().all()
    return {"players":[dict(r) for r in rows]}

@app.post("/api/admin/ban")
def admin_ban(b:AdminBan,x_admin_secret:Optional[str]=Header(None)):
    admin_check(x_admin_secret)
    until=(now()+datetime.timedelta(hours=b.hours)) if b.banned and b.hours>0 else None
    with engine.begin() as c:
        res=c.execute(text("UPDATE players SET is_banned=:b,ban_reason=:r,ban_until=:u WHERE tg_id=:id"),
          {"b":b.banned,"r":b.reason if b.banned else "","u":until,"id":b.tg_id})
        if not res.rowcount:raise HTTPException(404,"Player not found")
        log_admin(c,"ban" if b.banned else "unban",b.tg_id,b.reason)
    return {"ok":True}

@app.post("/api/admin/adjust")
def admin_adjust(b:AdminAdjust,x_admin_secret:Optional[str]=Header(None)):
    admin_check(x_admin_secret)
    with engine.begin() as c:
        p=c.execute(text("SELECT coins,gems FROM players WHERE tg_id=:u"),{"u":b.tg_id}).mappings().first()
        if not p:raise HTTPException(404,"Player not found")
        nc=max(0,p["coins"]+b.coins);ng=max(0,p["gems"]+b.gems)
        c.execute(text("UPDATE players SET coins=:c,gems=:g WHERE tg_id=:u"),{"c":nc,"g":ng,"u":b.tg_id})
        log_admin(c,"currency_adjust",b.tg_id,f"coins={b.coins}, gems={b.gems}")
    return {"ok":True,"coins":nc,"gems":ng}

@app.post("/api/admin/characters")
def admin_characters(x_admin_secret:Optional[str]=Header(None)):
    admin_check(x_admin_secret)
    with engine.connect() as c:rows=c.execute(text("SELECT * FROM characters ORDER BY created_at DESC")).mappings().all()
    return {"characters":[dict(r) for r in rows]}

@app.post("/api/admin/character/save")
def admin_character_save(b:CharacterInput,x_admin_secret:Optional[str]=Header(None)):
    admin_check(x_admin_secret)
    if b.power<1 or len(b.character_key)>64:raise HTTPException(400,"Invalid character values")
    with engine.begin() as c:
        c.execute(text("""INSERT INTO characters(character_key,name,rarity,element,power,skill,image_url,active)
          VALUES(:k,:n,:r,:e,:p,:s,:i,:a) ON CONFLICT(character_key) DO UPDATE SET
          name=EXCLUDED.name,rarity=EXCLUDED.rarity,element=EXCLUDED.element,power=EXCLUDED.power,
          skill=EXCLUDED.skill,image_url=EXCLUDED.image_url,active=EXCLUDED.active"""),
          {"k":b.character_key.strip(),"n":b.name,"r":b.rarity,"e":b.element,"p":b.power,"s":b.skill,"i":b.image_url,"a":b.active})
        log_admin(c,"character_save",b.character_key,b.name)
    return {"ok":True}

@app.post("/api/admin/character/delete")
def admin_character_delete(payload:dict,x_admin_secret:Optional[str]=Header(None)):
    admin_check(x_admin_secret);key=str(payload.get("character_key",""))
    with engine.begin() as c:
        c.execute(text("DELETE FROM player_characters WHERE character_key=:k"),{"k":key})
        c.execute(text("DELETE FROM characters WHERE character_key=:k"),{"k":key})
        log_admin(c,"character_delete",key)
    return {"ok":True}

@app.post("/api/admin/missions")
def admin_missions(x_admin_secret:Optional[str]=Header(None)):
    admin_check(x_admin_secret)
    with engine.connect() as c:rows=c.execute(text("SELECT * FROM missions ORDER BY id DESC")).mappings().all()
    return {"missions":[dict(r) for r in rows]}

@app.post("/api/admin/mission/create")
def admin_mission_create(b:MissionInput,x_admin_secret:Optional[str]=Header(None)):
    admin_check(x_admin_secret)
    if b.target<1 or min(b.reward,b.reward_gems,b.reward_xp)<0:raise HTTPException(400,"Invalid mission rewards/target")
    with engine.begin() as c:
        mid=c.execute(text("SELECT COALESCE(MAX(id),0)+1 FROM missions")).scalar()
        c.execute(text("""INSERT INTO missions(id,title,description,reward,target,active,mission_type,reward_gems,reward_xp)
          VALUES(:id,:t,:d,:r,:ta,:a,:mt,:g,:x)"""),
          {"id":mid,"t":b.title,"d":b.description,"r":b.reward,"ta":b.target,"a":b.active,"mt":b.mission_type,"g":b.reward_gems,"x":b.reward_xp})
        log_admin(c,"mission_create",mid,b.title)
    return {"ok":True,"id":mid}

@app.post("/api/admin/mission/toggle")
def admin_mission_toggle(payload:dict,x_admin_secret:Optional[str]=Header(None)):
    admin_check(x_admin_secret);mid=int(payload.get("id",0));active=bool(payload.get("active",False))
    with engine.begin() as c:
        c.execute(text("UPDATE missions SET active=:a WHERE id=:i"),{"a":active,"i":mid})
        log_admin(c,"mission_toggle",mid,str(active))
    return {"ok":True}

@app.post("/api/admin/mission/delete")
def admin_mission_delete(payload:dict,x_admin_secret:Optional[str]=Header(None)):
    admin_check(x_admin_secret);mid=int(payload.get("id",0))
    with engine.begin() as c:
        c.execute(text("DELETE FROM player_missions WHERE mission_id=:i"),{"i":mid})
        c.execute(text("DELETE FROM missions WHERE id=:i"),{"i":mid})
        log_admin(c,"mission_delete",mid)
    return {"ok":True}

@app.post("/api/admin/codes")
def admin_codes(x_admin_secret:Optional[str]=Header(None)):
    admin_check(x_admin_secret)
    with engine.connect() as c:rows=c.execute(text("SELECT * FROM claim_codes ORDER BY created_at DESC LIMIT 200")).mappings().all()
    return {"codes":[dict(r) for r in rows]}

@app.post("/api/admin/code/create")
def admin_code_create(b:CodeInput,x_admin_secret:Optional[str]=Header(None)):
    admin_check(x_admin_secret)
    code=b.code.strip().upper()
    if not code or len(code)>48:raise HTTPException(400,"Code must be 1–48 characters")
    if b.code_type not in ("common","unique"):raise HTTPException(400,"Code type must be common or unique")
    if b.code_type=="unique" and not b.assigned_tg_id:raise HTTPException(400,"Unique code requires assigned Telegram player ID")
    if min(b.coins,b.gems,b.xp,b.max_claims)<0:raise HTTPException(400,"Rewards/claim limit cannot be negative")
    def parse_dt(v):
        if not v:return None
        try:
            dt=datetime.datetime.fromisoformat(v.replace("Z","+00:00"))
            return dt.replace(tzinfo=None) if dt.tzinfo else dt
        except ValueError:raise HTTPException(400,"Invalid date/time format")
    with engine.begin() as c:
        c.execute(text("""INSERT INTO claim_codes(code,code_type,assigned_tg_id,coins,gems,xp,item_reward,starts_at,expires_at,max_claims)
          VALUES(:c,:t,:u,:co,:g,:x,:it,:s,:e,:m)"""),
          {"c":code,"t":b.code_type,"u":b.assigned_tg_id if b.code_type=="unique" else None,
           "co":b.coins,"g":b.gems,"x":b.xp,"it":b.item_reward,"s":parse_dt(b.starts_at),"e":parse_dt(b.expires_at),"m":b.max_claims})
        log_admin(c,"code_create",code,b.code_type)
    return {"ok":True,"code":code}

@app.post("/api/admin/code/toggle")
def admin_code_toggle(payload:dict,x_admin_secret:Optional[str]=Header(None)):
    admin_check(x_admin_secret);code=str(payload.get("code","")).upper();active=bool(payload.get("active",False))
    with engine.begin() as c:
        c.execute(text("UPDATE claim_codes SET active=:a WHERE code=:c"),{"a":active,"c":code})
        log_admin(c,"code_toggle",code,str(active))
    return {"ok":True}

@app.post("/api/admin/logs")
def admin_logs(x_admin_secret:Optional[str]=Header(None)):
    admin_check(x_admin_secret)
    with engine.connect() as c:rows=c.execute(text("SELECT * FROM admin_logs ORDER BY id DESC LIMIT 100")).mappings().all()
    return {"logs":[dict(r) for r in rows]}

@app.post("/telegram/webhook")
async def telegram_webhook(request:Request):
    if WEBHOOK_SECRET and request.headers.get("x-telegram-bot-api-secret-token")!=WEBHOOK_SECRET:raise HTTPException(403,"Invalid webhook secret")
    update=await request.json();msg=update.get("message",{})
    if msg.get("text","").startswith("/start"):
        chat=msg.get("chat",{}).get("id")
        if chat and BOT_TOKEN:
            keyboard={"inline_keyboard":[[{"text":"🎮 Play Anime RPG","web_app":{"url":WEBAPP_URL}}]]} if WEBAPP_URL else None
            payload={"chat_id":chat,"text":"⚔️ Welcome to Anime RPG Arena! Tap below to enter the game."}
            if keyboard:payload["reply_markup"]=keyboard
            async with httpx.AsyncClient() as client:await client.post(f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",json=payload)
    return {"ok":True}
