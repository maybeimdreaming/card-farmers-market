Card Farmer's Market farms your Steam trading card drops, then sells each card or turns it into gems by rules you set.

**Card Farmer's Market 1.1** adds the Keys tab for Steam keys and Humble Bundle, works in your Steam wallet's own currency, and fixes eight bugs.

**New**
- **Keys tab: add Steam keys in bulk.** Paste any text and every Steam key in it is added to your account one after another, with each result shown: added, owned already, wrong region, invalid, already used, needs the base game, or a wallet code. When a line names the game and you already own it, that key isn't tried, so it stays giftable and doesn't use up Steam's limit of about ten tries an hour. When Steam says "too many attempts", the rest wait an hour and carry on by themselves, even after a restart.
- **Humble Bundle.** Sign in to Humble Bundle in a window of the app, then **Scan library** finds the Steam keys in your Humble library for games you don't have yet and queues them. **Reveal keys** reveals the unrevealed ones worth having, one per game you don't own, after you confirm the list (Humble doesn't let a reveal be undone). Keys for games you already own stay unrevealed, so you can still gift them, and out-of-stock keys are spotted and left alone.
- Your keys and your Humble sign-in are kept only on your computer.

**Changed**
- **Prices in your Steam wallet's currency.** Until now everything was priced in US dollars. With a wallet in euros, pounds or any other currency, listings were priced as if your money were US cents, buy orders were refused, and order books looked empty. 1.1 finds your wallet's currency, then prices, buys and sells in it and shows money in it throughout. Dollar wallets work as before.

**Fixed**
- **Cards stay above your minimum price.** A card whose price fell after it was queued was listed below your minimum anyway. It now stays in your inventory. A price under your minimum that you were shown and chose to sell at still goes.
- **No more 5¢ booster packs.** A booster pack Steam had no price for was listed for 5¢. It now stays in your inventory for you to sell from the Items tab.
- **Level up with buy orders keeps to its cost.** When prices had risen since you planned a level, its buy orders could cost far more than the plan said. They now stay within about the plan's cost, as buying at once already did.
- **Cancel all finishes the job.** When one buy order filled a moment before you cancelled, every order after it stayed open and kept spending from your wallet. Cancelling now carries on past it.
- **New buy orders aren't forgotten.** A buy order placed while the app was checking your orders could drop off its list, so the app could no longer cancel it later.
- **Booster packs unpack enough gems.** Making a pack unpacked one sack of gems when it needed more, and Steam then refused to make the pack.
- **Farming keeps going when a save fails.** One failed save (a full disk, or on Windows a virus scanner or backup tool holding the file) quietly stopped farming or the job queue while the window still looked normal. Both now try again next round.
- **Stop works every time.** Pressing Stop could come back as an error.

## Downloads

| System | File | How to start it |
|---|---|---|
| Windows 10 / 11 (64-bit) | `Card-Farmers-Market-Windows.zip` | Unzip it anywhere and run **Card Farmer's Market.exe** in the `Card Farmer's Market` folder. Windows may warn that the app is from an unknown publisher: choose **More info → Run anyway**. |
| macOS 12 or newer, Apple silicon or Intel | `Card-Farmers-Market-macOS.zip` | Unzip it and move **Card Farmer's Market** to Applications. The first time, right-click it and choose **Open**, then **Open** again (it isn't notarised by Apple). |
| Linux | `card-farmers-market.pyz` | `chmod +x card-farmers-market.pyz && ./card-farmers-market.pyz`. Needs Python 3.10+, GTK 4, libadwaita and WebKitGTK 6 with PyGObject (most GNOME and KDE desktops have them). |

Steam must be running and signed in. Sign-in is by QR code with the Steam mobile app; it never sees your password. Market listings still need your OK in the Steam mobile app.

The Windows and macOS downloads contain Python and the pywebview library; their licences are in `THIRD-PARTY-NOTICES.txt` inside the download.

The `Card-Farm-*` files and `card-farm.pyz` are the same program under the old names, kept so copies from before 0.3.0-beta.10 can still update themselves. `-macOS-Intel.zip` is the same as `-macOS.zip`.
