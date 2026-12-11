# Instagram auto-post for @teamit_marketing

Your team fills in the **TeamIT Instagram Upload Tracker** Google Sheet. Every 15 minutes
GitHub checks the sheet, posts any row whose time has come through Instagram's official
API, and writes the result (posted / failed / skipped) back into the same row.

```
Google Sheet (Schedule tab)  --->  GitHub Actions, every 15 min  --->  Instagram
         ^                                   |
         +------- status, post ID, error ----+
Media: GitHub media/ folder, any public link, or a Google Drive link
```

The sheet's **Guide** tab explains every column. Its ID is stored in the `SHEET_ID` repository variable.

## One-time setup

### 1. GitHub repository
1. On github.com create a new **public** repository, e.g. `teamit-instagram`.
   Media in the `media/` folder is fetched by Instagram from the repo's public links.
2. Upload all files from this folder, including `.github`. Use GitHub Desktop
   ("Add existing repository", then Publish) or `git push`.

### 2. Instagram access token (Instagram API with Facebook login)
Meta app: **TeamIT Autopost**. It uses the Facebook Page **Teamit Marketing**, which is linked to @teamit_marketing.
1. Graph API Explorer: select the app and add the permissions `instagram_basic`, `instagram_content_publish`,
   `pages_show_list`, `pages_read_engagement` and `business_management`, then **Generate Access Token**.
2. Extend it in the Access Token Debugger (**Extend Access Token**).
3. In the Explorer, paste the extended token and run `me/accounts?fields=name,access_token`.
   The `access_token` of **Teamit Marketing** is a Page token that does not expire.
4. Save it in GitHub: **Settings → Secrets and variables → Actions → New repository secret**,
   name `IG_ACCESS_TOKEN`. Also add the variable `IG_USER_ID` = the Instagram account ID.

### 3. Let GitHub edit the Google Sheet (service account)
1. console.cloud.google.com, then create a project (e.g. `teamit-autopost`).
2. **APIs & Services → Library**, then enable **Google Sheets API**.
3. **IAM & Admin → Service Accounts → Create service account** (any name). No roles needed.
4. Open it, then **Keys → Add key → Create new key → JSON**. A .json file downloads.
5. In the Google Sheet click **Share**, paste the service account's email
   (ends in `iam.gserviceaccount.com`), choose **Editor**, then Send.
6. In GitHub, add a secret named `GOOGLE_SERVICE_ACCOUNT_JSON` and paste the whole
   content of the .json file. Then delete the .json file from your PC.
7. In GitHub, **Variables** tab, then **New repository variable**: name `SHEET_ID`, value = the
   long ID in the sheet's URL (between `/d/` and `/edit`).

### 4. Turn on Actions
Open the **Actions** tab and enable workflows. To test right away, use
**Instagram auto-post → Run workflow**.

## Daily use
1. Add a row on the **Schedule** tab: date, time (IST), type, caption, hashtags, media.
2. For media, use one of these:
   - a file pushed to the GitHub `media/` folder (write its file name, e.g. `diwali.jpg`)
   - a Google Drive link to a file shared as **Anyone with the link**
   - any other public https link
3. Leave **Status** empty. Type `hold` to pause a row.

If a row turns red (`failed`), read the **Error** column, fix the row, and clear Status.

## Good to know
- **Timing:** GitHub's timer can run late, so posts go out within about 5–20 minutes of the time set.
  Rows found more than 24 hours late are marked `skipped`.
- **Token:** a Page token made from an extended user token does not expire. It stops working only if
  the password changes or the app loses access; then repeat step 2.
- **Large Drive videos:** if a reel from Drive fails, push the video to the `media/` folder instead.
- **Reels from GitHub fail with a format error?** Turn on GitHub Pages (Settings → Pages,
  main branch) and set the variable `MEDIA_BASE_URL` to
  `https://<username>.github.io/<repo>/media`.
- **Limits:** photos are JPEG up to 8 MB; reels are MP4 up to 15 minutes; captions are max 2,200 characters
  and 30 hashtags; max 100 posts per 24 hours.
- **Without the sheet:** if `SHEET_ID` is not set, the bot reads `schedule.csv` in the repo instead.
- **Check without posting:** `DRY_RUN=1 python poster.py`.
