Card Farmer's Market farms your Steam trading card drops, then sells each card or turns it into gems by rules you set.

**Card Farmer's Market 1.1** adds the Keys tab for redeeming Steam keys in bulk, works in your Steam wallet's own currency, and fixes a dozen bugs.

**New**
- **Keys tab: redeem Steam keys in bulk.** Paste anything with Steam keys in it (an email, a Humble page, a list) and only the keys are kept, separated by commas. Steam takes one key at a time, so the app redeems them one after another, and each key leaves the list once its game is in your library.
- **Keys are safe when Steam says slow down.** Waiting keys are saved on your computer before the first one is tried. After too many tries in an hour, the rest wait and carry on by themselves, even after a restart.
- **Keys that don't work stay listed with the reason:** wrong region, invalid, already used, needs the base game, or a wallet code. Keys that need a base game are tried once more after the others. When the text names a game you already own beside its key, that key isn't tried, so you can still gift it.

**Changed**
- **Prices in your Steam wallet's currency.** Until now everything was priced in US dollars. With a wallet in euros, pounds or any other currency, listings were priced as if your money were US cents, buy orders were refused, and order books looked empty. 1.1 finds your wallet's currency, then prices, buys and sells in it and shows money in it throughout. Your minimum prices, spending limits and price alerts are converted to it once, at the market's rate, and the Activity list says so. Dollar wallets work as before.

**Fixed**
- **Cards stay above your minimum price.** A card whose price fell after it was queued, or whose minimum you raised meanwhile, was listed below your minimum anyway. It now stays in your inventory. A price under your minimum that you saw in review and chose to sell at still goes.
- **No more 5¢ booster packs.** A booster pack Steam had no price for was listed for 5¢, and one worth less than your item minimum was listed at the minimum. Both now stay in your inventory for you to sell from the Items tab.
- **Level up with buy orders keeps to its cost.** When prices had risen since you planned a level, its buy orders could cost far more than the plan said. They now stay within a quarter over the plan's cost, as buying at once already did, and a set whose cards were partly bought stays protected if the rest are called off.
- **Cancel all finishes the job.** When one buy order filled a moment before you cancelled, or Steam didn't answer for one, every order after it stayed open and kept spending from your wallet. Cancelling now carries on past it and tells you which ones to cancel again.
- **New buy orders aren't forgotten.** A buy order placed while the app was checking your orders could drop off its list, so the app could no longer cancel it later.
- **Booster packs unpack enough gems.** Making a pack unpacked one sack of gems when it needed more, and Steam then refused to make the pack.
- **Farming keeps going when a save fails.** One failed save (a full disk, or on Windows a virus scanner or backup tool holding the file) quietly stopped farming or the job queue while the window still looked normal. Both now try again next round, and the Activity list tells you once an hour.
- **Stop works every time.** Pressing Stop could come back as an error, or miss a game that was just starting.
- **A damaged settings or state file no longer stops the app from opening.** A setting with a value it can't use goes back to its default, and a file that's only locked for a moment (another program, permissions) is left as it is instead of being set aside, which could sign you out.

**Coming from 1.0.1 or older:** those versions stopped working when Steam rebuilt its market; 1.0.2 and this one work with it. On Windows with 1.0 or older, download this version from this page instead of using the Update button, because the older updater could delete the app when a download went wrong.

**Known limit:** when you search for an item to set a price alert, Steam now groups the different wears of a Counter-Strike skin and shows only one of them.

## Downloads

| System | File | How to start it |
|---|---|---|
| Windows 10 / 11 (64-bit) | `Card-Farmers-Market-Windows.zip` | Unzip it anywhere and run **Card Farmer's Market.exe** in the `Card Farmer's Market` folder. Windows may warn that the app is from an unknown publisher: choose **More info → Run anyway**. |
| macOS 12 or newer, Apple silicon or Intel | `Card-Farmers-Market-macOS.zip` | Unzip it and move **Card Farmer's Market** to Applications. The first time, right-click it and choose **Open**, then **Open** again (it isn't notarised by Apple). |
| Linux | `card-farmers-market.pyz` | `chmod +x card-farmers-market.pyz && ./card-farmers-market.pyz`. Needs Python 3.10+, GTK 4, libadwaita and WebKitGTK 6 with PyGObject (most GNOME and KDE desktops have them). |

Steam must be running and signed in. Sign-in is by QR code with the Steam mobile app; it never sees your password. Market listings still need your OK in the Steam mobile app.

The Windows and macOS downloads contain Python and the pywebview library; their licences are in `THIRD-PARTY-NOTICES.txt` inside the download.

The `Card-Farm-*` files and `card-farm.pyz` are the same program under the old names, kept so copies from before 0.3.0-beta.10 can still update themselves. `-macOS-Intel.zip` is the same as `-macOS.zip`.
