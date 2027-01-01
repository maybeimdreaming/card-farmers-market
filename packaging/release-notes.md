Card Farmer's Market farms your Steam trading card drops, then sells each card or turns it into gems by rules you set.

**Card Farmer's Market 1.0.2** makes the app work with Steam's rebuilt Community Market. **Every earlier version has stopped working: please update.**

**Fixed**
- **"HTTP 404 from /market/..." errors.** Steam removed the market addresses the app used for searching prices and for reading your listings, buy orders and sales. Without them, older versions can't price or review cards, check card sets or plan a level. 1.0.2 uses Steam's new ones.
- **"Too many requests" that never ended.** Steam's market also began refusing requests written the way the app wrote them, however few it sent. They now pass.
- **Fewer requests to Steam.** A game's card prices now come in one request instead of one for every ten cards.
- **A list cut short isn't trusted.** If Steam shows only part of your listings or buy orders, the app now tries again instead of taking the missing ones for sold or filled.

**Updating:** use the Update button in the app. On Windows with 1.0 or older, download it from this page instead, because the older updater could delete the app when a download went wrong.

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
