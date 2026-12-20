# Apple job alert

Get a Telegram message when a new role appears in an Apple careers search. Out of the box it watches four searches in the US and London: "Data Scientist" anywhere in the listing, "Research Scientist" or "Machine Learning" in the title, and titles with both "AI" and "Engineer". You can point it at any other search.

It is one Python file with nothing to install. Run it from your own computer with cron, or on AWS so it works while your computer is off.

## Setup

You need Python 3.9 or newer and a Telegram account.

1. **Get the code.**

   ```bash
   git clone https://github.com/ayusuf9/aapl-script-automation.git
   cd aapl-script-automation
   ```

2. **Create a Telegram bot.** In Telegram, message [@BotFather](https://t.me/BotFather), send `/newbot` and follow the prompts. Copy the token it gives you. Then open your new bot and press **Start**, or it can't message you.

3. **Find your chat ID.** Open `https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser, with your token in place of `<TOKEN>`, and look for `"chat":{"id":123456789`. If the list is empty, send the bot a message and reload.

4. **Save both** in a file named `.env` beside the script. Git ignores this file, so your token stays off GitHub.

   ```
   TELEGRAM_BOT_TOKEN=123456:ABC-your-token
   TELEGRAM_CHAT_ID=123456789
   ```

5. **Try it.**

   ```bash
   python3 check_apple_jobs.py --dry-run   # checks, but sends nothing and saves nothing
   python3 check_apple_jobs.py             # the real thing
   ```

   The first real run sends "Apple job alerts are on" and records the roles already listed. After that you only hear about new ones.

## Run it on a schedule

### On your computer

Add a line to your crontab (`crontab -e`) with your own paths. This one checks at 8 am and 7 pm:

```
0 8,19 * * * /usr/bin/python3 /full/path/to/check_apple_jobs.py >> /full/path/to/alert.log 2>&1
```

The computer has to be awake at those times.

### On AWS

Finish the setup above first. You also need an AWS account and the [AWS command-line tool](https://aws.amazon.com/cli/), signed in with a default region set.

```bash
aws/deploy.sh          # create or update everything
aws/deploy.sh test     # send a test message from AWS
aws/deploy.sh check    # run a check without sending or saving anything
aws/deploy.sh logs     # show the last day's log lines
aws/deploy.sh remove   # delete everything again
```

It checks at 8 am and 7 pm Pacific. To change that, edit the two marked lines in `aws/template.yaml` and run `aws/deploy.sh` again.

The Telegram settings are read from `.env` on the first deploy only. If you were using cron, remove that line so you don't get every alert twice.

## Watch a different search

Run a search on [jobs.apple.com](https://jobs.apple.com/en-us/search) and copy the address from your browser.

To watch that one search instead of the built-in ones, add it to `.env`:

```
SEARCH_URL=paste-the-address-here
```

To watch several, or on AWS, edit the `DEFAULT_SEARCHES` list near the top of `check_apple_jobs.py` and deploy again. Each entry is one address, with three options:

- `title="..."` keeps only roles with that text in the title. Apple's own search also matches descriptions.
- `title_words=("AI", "Engineer")` keeps only roles whose title has every one of those as a whole word, in any order.
- `recent_only=True` is for searches with more than 200 results. It reads only the newest pages, so the address must contain `sort=newest`. Without it, a search over 200 results is treated as an error.

When you add a search, the roles it already lists are recorded without alerts.

## Good to know

- After 7 quiet days you get a silent "still watching" note, so you know it's alive.
- If several checks in a row fail, it tells you, and tells you again when it recovers.
- To alert a group, add the bot to it and use the group's chat ID, which starts with `-`.
- The other settings are listed at the top of `check_apple_jobs.py`.
- Apple's website terms don't allow automated access. This script makes a couple of requests per check, so use it at your own risk. The site's own saved-search email alerts are the official alternative.
