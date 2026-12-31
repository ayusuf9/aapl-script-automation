# Apple, NVIDIA, Amazon, Microsoft AI, OpenAI Foundation and Anthropic job alert

Get a Telegram message when a new role appears on Apple's, NVIDIA's, Amazon's, Microsoft AI's, the OpenAI Foundation's or Anthropic's careers site. Out of the box it watches roles in the US and UK (London only, for Apple; California only, for Amazon) whose title contains "Data Scientist", "Research Scientist", "Machine Learning", or both "AI" and "Engineer". For Apple, "Data Scientist" may also appear in the description. You can point it at other searches.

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

   The first real run sends "Job alerts are on" and records the roles already listed. After that you only hear about new ones.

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

It checks six times a day: 7 am, 10 am, 12 pm, 3 pm, 5 pm and 8 pm Pacific. To change that, edit the two marked lines in `aws/template.yaml` and run `aws/deploy.sh` again.

The Telegram settings are read from `.env` on every deploy. If you were using cron, remove that line so you don't get every alert twice.

Optional: add `ALARM_EMAIL=you@example.com` to `.env` and deploy. AWS then emails you if a run crashes, times out, cannot reach Telegram, or stops running for a day, which the script cannot tell you on Telegram itself. AWS sends a confirmation link first.

## Watch a different search

The searches are the `DEFAULT_SEARCHES` list near the top of `check_apple_jobs.py`. Edit it and deploy again. Each entry is one address copied from your browser, with these options:

- `title="..."` keeps only roles with that text in the title.
- `title_words=("AI", "Engineer")` keeps only roles whose title has every one of those as a whole word, in any order.
- `recent_only=True` reads only the newest pages, back a few days from the previous check. The address must sort newest first.
- `countries=("united-states", "united-kingdom")`, for Microsoft AI, the OpenAI Foundation and Anthropic only, keeps roles with at least one location in one of those countries.

**Apple:** run a search on [jobs.apple.com](https://jobs.apple.com/en-us/search). Its search also matches descriptions. A search over 200 results needs `recent_only=True` and `sort=newest`, or it is treated as an error.

**NVIDIA:** its keyword search matches most jobs, so filter by title instead. Use `https://jobs.nvidia.com/careers?location=...&sort_by=timestamp` with `recent_only=True`. NVIDIA refuses requests that come too fast, so the script waits 3 seconds between pages.

**Amazon:** search on [atoz.amazon](https://atoz.amazon/en-us/jobs/search) and copy the address. Its search is loose, so give every entry a title filter. The place in `loc=` must be listed in `AMAZON_PLACES` in the script (California to start with). A search over 200 results needs `recent_only=True`, which reads its newest 200. The results come from Amazon's older `amazon.jobs` site; if Amazon retires it, you get a "not working" warning.

**Microsoft AI:** use `https://microsoft.ai/careers/?q=AI+Engineer#join-the-team` with a title filter and, if you like, `countries`. The `q=` part only sets what the link opens. The script reads the whole [careers page](https://microsoft.ai/careers/) once per check and applies your filters itself, so leave out the site's own location and discipline filters. A country matches every place whose name ends in it, such as `london-united-kingdom`, which leaves out broader places like "North America" and "Remote - EMEA". The page gives no posting dates, so these alerts have none and `recent_only=True` is refused.

**OpenAI Foundation:** use `https://openaifoundation.org/careers#open-roles` with a title filter and, if you like, `countries`. The roles come in one request from the public feed on Ashby, the hiring service behind the [careers page](https://openaifoundation.org/careers), and the alerts link back to that site. A role that names no country, as a remote one might, is kept. The list is always read in full, so `recent_only=True` is refused.

**Anthropic:** use `https://www.anthropic.com/careers/jobs` with a title filter and, if you like, `countries`. The roles come in one request from the public feed on Greenhouse, the hiring service behind the [jobs page](https://www.anthropic.com/careers/jobs), and the alerts link to the same Greenhouse postings that page does. Locations there are free text, so only `united-states` and `united-kingdom` can be used. A role whose location names no country, such as a bare "Remote-Friendly", is kept. The list is always read in full, so `recent_only=True` is refused.

To watch a single Apple search instead, set `SEARCH_URL=paste-the-address-here` in `.env`.

When you add a search, the roles it already lists are recorded without alerts.

## Good to know

- After 7 quiet days you get a silent "still watching" note, so you know it's alive.
- If several checks of a site fail in a row, it tells you, and tells you again when it recovers. A problem with one site does not hold back alerts from the others.
- To alert a group, add the bot to it and use the group's chat ID, which starts with `-`.
- A role is remembered until no search has listed it for 90 days. If it is posted again after that, you hear about it again.
- The other settings are listed at the top of `check_apple_jobs.py`.
- The tests need nothing installed and touch no network: `python3 -m unittest discover tests`.
- Apple's and Amazon's website terms don't allow automated access. This script makes about 25 requests per check across the six sites, so use it at your own risk. Apple's own saved-search email alerts are the official alternative.
