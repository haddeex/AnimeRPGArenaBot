# Anime RPG Arena — Advanced Telegram Mini App

Anime-themed Telegram Mini App starter with FastAPI, PostgreSQL, Telegram Web App authentication, turn-based friend battles, a graphical admin dashboard, player moderation, character and mission management, and common/personal claim codes.

## Included

### Player app
- Telegram `initData` HMAC authentication and stale-session check.
- Player profile, levels, XP, coins and gems.
- Daily login reward and mission rewards.
- Friend challenge and turn-based battles.
- Common redeem codes (one claim per player) and unique codes (assigned Telegram ID only).
- Code start/expiry time, global claim limit, deactivate/reactivate and claim tracking.
- Player-facing ban enforcement.

### Admin dashboard (`/admin`)
- Player list/search; permanent or timed ban/unban with reason.
- Add/remove coins and gems.
- Create/edit-by-key/delete characters: name, rarity, element, power, skill, optional image URL.
- Create daily/weekly/achievement missions with target and coin/gem/XP rewards; enable/disable/delete.
- Create common and unique claim codes; assign unique codes to a Telegram ID; rewards, start time, expiry and max claims; activate/deactivate.
- Admin action logs and overview metrics.

## Setup (Android Chrome friendly)

1. Download and extract the ZIP.
2. Create a Telegram bot with `@BotFather` → `/newbot`. Keep the token private.
3. Create a GitHub repository and upload the extracted project files, preserving `app/static/`.
4. Create a PostgreSQL database and a Python web service on Render (or another host).
5. Build command: `pip install -r requirements.txt`
6. Start command: `uvicorn app.main:app --host 0.0.0.0 --port $PORT`
7. Add environment variables:
   - `BOT_TOKEN`: token from BotFather
   - `BOT_USERNAME`: bot username without @
   - `WEBAPP_URL`: deployed HTTPS URL
   - `DATABASE_URL`: PostgreSQL connection URL
   - `ADMIN_SECRET`: long private random secret
   - `WEBHOOK_SECRET`: separate random secret, 32+ characters
8. Deploy and open `https://YOUR-APP.onrender.com/`.
9. Set Telegram bot menu button using BotFather `/setmenubutton`; choose your bot, button text `Play RPG`, then the HTTPS app URL.
10. Set webhook by opening this URL in a browser (replace values; do not share it because it contains your bot token):
   `https://api.telegram.org/botBOT_TOKEN/setWebhook?url=https://YOUR-APP.onrender.com/telegram/webhook&secret_token=WEBHOOK_SECRET`
11. Open the bot and press Start, then launch the Mini App.
12. Admin panel: `https://YOUR-APP.onrender.com/admin` → enter `ADMIN_SECRET`.

## Admin workflow

- **Ban/unban:** Players tab → search player → BAN. Enter reason and hours; `0` means permanent. Unban from same row.
- **Characters:** Characters tab → fill character key/name/rarity/element/power/skill and optional image URL → Save. Reusing a key updates that character.
- **Missions:** Missions tab → set type, target and rewards → Create. Enable/disable/delete from the list.
- **Common code:** Claim Codes tab → choose Common, set reward and optional expiry/claim limit. Each Telegram player can claim it once.
- **Unique code:** Choose Unique and enter the assigned player's numeric Telegram ID. Only that player can redeem it, once.
- **Claim limits:** `0` means unlimited total claims. Expiry is optional. Disable a code to stop future redemptions.
- Players redeem codes from the Home screen's Daily Redeem Code panel.

## Important deployment notes

- Never put bot tokens, admin secrets or webhook secrets in frontend code or GitHub.
- HTTPS is required for Telegram Mini Apps.
- Use a persistent PostgreSQL database and backups for production. Render free web services may sleep; free database plans have limits and may expire. Check the host's current terms before relying on free tiers.
- The battle engine is a turn-based friend duel starter, not a high-scale real-time action game. Solo training remains a simple demo.
- Character management currently stores character definitions and exposes them to the app; full gacha, equipping, progression trees and character-based battle stats are not implemented yet.
- Mission creation/rewards are supported; mission progress automation is starter-level and should be expanded for each gameplay event before production.
- Admin dashboard is protected by a shared `ADMIN_SECRET`; restrict who can access it and use a strong secret.
- This is a working starter project, not a fully load-tested commercial game. Test on a staging bot/database before launch.

## API notes

Player endpoints use JSON body `{ "initData": "Telegram.WebApp.initData" }`:
- `POST /api/bootstrap`
- `POST /api/daily`
- `POST /api/claim`
- `POST /api/redeem` with `code`
- `POST /api/characters`
- Existing battle endpoints: `/api/invite`, `/api/invites`, `/api/accept`, `/api/battles`, `/api/battle/action`, `/api/battle/state`

Admin endpoints require header `X-Admin-Secret: ADMIN_SECRET`. The admin UI calls them directly.
