# Concept Ships autoposter: setup

This posts artwork from conceptships.org to the new Concept Ships Facebook Page on a schedule, for free,
and can also post to an Instagram account. It runs on GitHub Actions (free for public repositories) and
posts through Meta's own Graph API.

Each run, for one website post:
- **Facebook feed post:** up to 4 images, the title, Igor's original words, "Originally shared by Igor on
  Concept Ships, [month year]", a link to the website post, and hashtags.
- **Facebook Story:** the first image in a vertical 9:16 frame. (Meta's API posts the picture only:
  no link sticker and no tap-through to the feed post.)
- **Instagram (once you turn it on):** the same images as a carousel with the same caption minus the link
  (Instagram captions don't make links clickable), plus an Instagram Story.

About the link: Facebook limits many Pages to links in 2 posts or comments a month. If Facebook refuses
a post because of its link, the script reposts it without the link and leaves links out until the next month.

Default schedule: 3 posts a day (about 8 am, 12 pm and 4 pm Denver time in winter), newest posts first.
At that pace the 1,716 posts in the queue last about 19 months.
For 2 a day, delete one of the three `- cron:` lines in `.github/workflows/autopost.yml`.

Setup takes about 30–45 minutes. Meta's screens change often, so button names may differ slightly.

---

## 1. Make the GitHub repository

1. Sign in at github.com (or create a free account).
2. Click **+** (top right) > **New repository**.
3. Name it `concept-ships-autopost`. Choose **Public** (Actions are free and unlimited on public
   repositories; your Facebook token is stored as a secret and is never visible). Click **Create repository**.
4. On the new repository page, click **uploading an existing file**.
5. Unzip `concept-ships-autopost.zip` on your computer, open the folder, select **everything inside it**
   (including the `.github` and `state` folders) and drag it onto the GitHub page. Click **Commit changes**.
6. Check that the repository now shows `.github/workflows/autopost.yml`. If the `.github` folder didn't upload:
   click **Add file > Create new file**, type `.github/workflows/autopost.yml` as the name, paste in the
   contents of that file from the zip, and commit.

## 2. Make a Meta developer app (one time)

1. Go to developers.facebook.com and sign in with the Facebook account that manages the new Concept Ships Page.
   Accept the developer terms if asked.
2. Click **My Apps > Create App**.
3. Name it something like `Concept Ships Poster`.
4. When asked what the app is for, pick the option about **managing a Facebook Page / Page content**.
   If asked for an app type, choose **Business**. Finish creating the app.
5. Leave the app in development mode. You're the app's admin and the Page's admin, so it can post to your own Page
   without Meta's App Review.

## 3. Get the Page ID and a Page token that doesn't expire

1. Open the **Graph API Explorer**: developers.facebook.com/tools/explorer
2. On the right, under **Meta App**, pick your new app. Under **User or Page**, pick **User Token**.
3. Under **Permissions**, add: `pages_show_list`, `pages_read_engagement`, `pages_manage_posts`.
   If you'll use Instagram (now or later), also add `instagram_basic` and `instagram_content_publish`
   now, so you don't have to make a new token later. If you manage the Page through Meta Business
   Manager, Meta also asks for `ads_management` and `ads_read` for Instagram posting.
4. Click **Generate Access Token**. Approve, and make sure the Concept Ships Page is checked.
5. Make the token long-lived: click the blue **i** next to the token > **Open in Access Token Tool**,
   then click **Extend Access Token** at the bottom and copy the new token.
6. Back in the Graph API Explorer, paste that long-lived token into the **Access Token** box.
   In the query box type `me/accounts` and click **Submit**.
7. In the result, find the Concept Ships Page. Copy its `"id"` (the Page ID) and its `"access_token"`
   (the Page token). Keep them somewhere safe for the next step.
8. Optional check: paste the Page token into the Access Token Debugger (developers.facebook.com/tools/debug/accesstoken).
   **Expires** should say **Never**.

A Page token made this way has no expiry date, but it stops working if you change your Facebook
password or lose your role on the Page. If that happens, repeat this step and update the secret.

## 4. Store the ID and token as GitHub secrets

1. In your repository: **Settings > Secrets and variables > Actions > New repository secret**.
2. Name `FB_PAGE_ID`, value = the Page ID. Save.
3. **New repository secret** again: name `FB_PAGE_TOKEN`, value = the Page token. Save.

## 5. Test it

1. Open the **Actions** tab. If GitHub asks, click to enable workflows.
2. Click **Concept Ships autopost** on the left > **Run workflow**.
3. Mode **check-token** > **Run workflow**. Open the run. It should end with
   "Token works. Posting as Page: …". If it fails, redo step 3.
4. Run again with mode **dry-run**. This posts nothing. When it finishes, scroll to **Artifacts**
   and download `story-kit-…` (the previews) to see the images, Story and captions it would post.
5. Run again with mode **post** and count **1**. Check your Facebook Page for the post.

After that it runs by itself 3 times a day. You don't need to do anything else.

---

## Day to day

**Story images for hand-made link Stories (optional).** Set `story_kit: true` in `config.yaml` and each run
saves the Story images plus their links (Actions > a run > **Artifacts** > `story-kit-…`). In Meta Business Suite,
**Create story** > upload the image > add a **Link** sticker. If you do this, set `post_story: false` so
Stories don't post twice.

**Change settings** by opening `config.yaml` on GitHub and clicking the pencil icon:
- `paused: true` stops posting.
- `posts_per_run`: posts per scheduled run (3 runs a day).
- `order`: `newest`, `oldest` or `random`.
- `caption_template` and `hashtags`: what each post says.
- `link_in_caption: false` leaves the website link out of every post.
- `post_story: false` stops the automatic Facebook Stories.
- `skip_paths`: posts to never post. Holiday greetings and a few non-art posts are already listed.

**Change the times or number of runs** in `.github/workflows/autopost.yml`: each `- cron:` line is one run
(times are UTC; Denver is UTC−7 in winter, UTC−6 in summer). Delete a line for fewer runs.

**If something goes wrong**, GitHub emails you that the run failed. Open the run to read the message:
- "Invalid OAuth access token" or code 190: the token stopped working. Redo steps 3–4.
- A post that fails is not marked as posted, so it's retried on the next run.
- GitHub turns off scheduled runs in a public repository after 60 days with no repository activity. Each post saves
  the posting history back to the repository, which should count as activity. If posts ever stop, open
  **Actions** and re-enable the workflow.

## Instagram (optional, any time)

1. Make an Instagram account for Concept Ships and switch it to a **professional** account
   (Instagram app: Settings > Account type and tools).
2. Connect it to the Concept Ships Facebook Page (Facebook Page settings > **Linked accounts** > Instagram,
   or Meta Business Suite > Settings).
3. If your Page token doesn't include `instagram_basic` and `instagram_content_publish`, redo step 3 with them
   and update the `FB_PAGE_TOKEN` secret. The same Page token posts to both.
4. In `config.yaml`, under `instagram:`, change `enabled: false` to `enabled: true`.
5. Run the workflow with mode **check-token**. It should say "Instagram works too: @yourname".
   Then try **post** with count **1** and check both accounts.

Instagram notes: images are padded (never cropped) to the shapes Instagram accepts. The Instagram caption
says "link in bio", so put conceptships.org in the Instagram bio. If Instagram fails, the Facebook post still
goes out, and the run shows as failed so GitHub emails you.

**Posting history** is in `state/posted.json`. Delete an entry to let that post go out again.
