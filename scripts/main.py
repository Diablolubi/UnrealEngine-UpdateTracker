# main.py
# This script will contain the core logic for checking Unreal Engine updates.
import hashlib
import json
import os
import sys
import traceback
import requests
from github import Github, Auth
from github.GithubException import GithubException
from openai import OpenAI
import time
from datetime import datetime, timedelta, timezone

UE_REPO_NAME = "EpicGames/UnrealEngine" # Target repository
UE_BRANCH = os.environ.get("UE_BRANCH", "ue6-main") # Target branch
CHECKPOINT_REF = "report-state"
CHECKPOINT_PATH = "state.json"


def parse_utc(value):
    timestamp = datetime.fromisoformat(value)
    if timestamp.utcoffset() is None:
        raise ValueError("Commit range timestamps must include a UTC offset.")
    return timestamp.astimezone(timezone.utc)


def read_checkpoint(repository):
    try:
        state_file = repository.get_contents(CHECKPOINT_PATH, ref=CHECKPOINT_REF)
    except GithubException as error:
        if error.status != 404:
            raise
        return {}, None
    return json.loads(state_file.decoded_content), state_file.sha


def save_checkpoint(repository, checkpoints, state_sha, checkpoint):
    checkpoints[UE_BRANCH] = checkpoint
    content = json.dumps(checkpoints, indent=2, sort_keys=True) + "\n"
    message = "Record successful Unreal Engine report checkpoint"
    if state_sha:
        repository.update_file(CHECKPOINT_PATH, message, content, state_sha, branch=CHECKPOINT_REF)
    else:
        try:
            repository.get_git_ref(f"heads/{CHECKPOINT_REF}")
        except GithubException as error:
            if error.status != 404:
                raise
            default_tip = repository.get_branch(repository.default_branch).commit.sha
            repository.create_git_ref(f"refs/heads/{CHECKPOINT_REF}", default_tip)
        repository.create_file(CHECKPOINT_PATH, message, content, branch=CHECKPOINT_REF)
    print(f"Saved report checkpoint for {UE_BRANCH}.")


def commit_fingerprint(commit):
    # The tracker is public. Store a fingerprint of the private upstream SHA.
    return hashlib.sha256(commit.sha.encode("ascii")).hexdigest()


def fetch_commit_range(repository, tip, checkpoint, start, end, limit):
    if limit:
        return list(reversed(repository.get_commits(sha=tip.sha)[:limit]))

    if start:
        # Widen the API query at second precision, then apply the exact date range.
        one_second = timedelta(seconds=1)
        query = {"sha": tip.sha, "since": start - one_second}
        if end:
            query["until"] = end + one_second
        upper_bound = end.isoformat() if end else "the current branch tip"
        print(f"Backfilling {UE_BRANCH} commits from {start.isoformat()} through {upper_bound}.")
        commits = []
        for commit in reversed(list(repository.get_commits(**query))):
            date = commit.commit.committer.date
            if start < date and (end is None or date <= end):
                commits.append(commit)
        return commits

    if checkpoint:
        if commit_fingerprint(tip) == checkpoint["fingerprint"]:
            return []
        committed_at = parse_utc(checkpoint["committed_at"])
        one_second = timedelta(seconds=1)
        candidates = repository.get_commits(sha=tip.sha, since=committed_at - one_second,
                                            until=committed_at + one_second)
        base = next((commit for commit in candidates if commit_fingerprint(commit) == checkpoint["fingerprint"]), None)
        if base is None:
            raise RuntimeError(f"The saved checkpoint is no longer reachable from {UE_BRANCH}.")
    else:
        print(f"Initializing the report checkpoint at the current {UE_BRANCH} tip.")
        return []

    if base.sha == tip.sha:
        return []
    comparison = repository.compare(base.sha, tip.sha, comparison_commits_per_page=100)
    commits = list(comparison.commits)
    if comparison.status != "ahead" or len(commits) != comparison.total_commits:
        raise RuntimeError(f"Could not retrieve the complete commit range on {UE_BRANCH}.")
    return commits


def filter_commit(commit):
    """
    Performs primary filtering to exclude obviously unimportant commits.
    Returns True if the commit is potentially important, False otherwise.
    """
    commit_message = commit.commit.message.lower()
    files = list(commit.files)
    # Ignore commits that only touch documentation
    if all(f.filename.startswith("Documentation/") for f in files):
        return False
    # Ignore simple typo fixes
    if "typo" in commit_message and len(files) == 1:
        return False
    # Ignore merge commits without file changes
    if commit.parents and len(commit.parents) > 1 and not files:
        return False
    # Ignore localization-only changes
    if all("Localization/" in f.filename for f in files):
        return False
    return True


def analyze_commits_in_bulk(client, model_name, commits, report_language="Chinese"):
    """
    Analyzes a list of commits in bulk with the DeepSeek API and returns a formatted Markdown report.
    """
    print(f"Aggregating {len(commits)} commits for bulk analysis...")
    
    commits_data = []
    for commit in commits:
        # IMPORTANT: To comply with Epic Games' license and prevent leaking sensitive information,
        # DO NOT include file contents or diffs in the data sent to the AI.
        # Only commit messages and file paths are used.
        file_list = "\n".join([f"- {file.filename}" for file in commit.files])
        commit_info = f"""---
Commit: {commit.sha[:7]}
URL: {commit.html_url}
Message:
{commit.commit.message}
Files Changed:
{file_list}
"""
        commits_data.append(commit_info)
    
    aggregated_commits = "\n".join(commits_data)

    try:
        # Load the prompt from the external file
        with open("prompts/report_prompt.md", "r", encoding="utf-8") as f:
            prompt_template = f.read()
        
        prompt = prompt_template.format(
            report_language=report_language,
            aggregated_commits=aggregated_commits
        )

        print(f"  > Sending aggregated prompt to DeepSeek for {len(commits)} commits (Language: {report_language})...")
        
        response = client.chat.completions.create(
            model=model_name,
            messages=[
                {"role": "user", "content": prompt},
            ],
            stream=False,
        )
        response_text = response.choices[0].message.content
        
        print(f"  < Received bulk response from DeepSeek.")
        
        return response_text

    except FileNotFoundError:
        raise RuntimeError("prompts/report_prompt.md not found.")
    except Exception as e:
        raise RuntimeError(f"Error analyzing commits in bulk with AI: {e}") from e


def _run_graphql_query(query, variables, pat):
    """A helper function to run a GraphQL query."""
    headers = {"Authorization": f"bearer {pat}"}
    response = requests.post(
        'https://api.github.com/graphql',
        json={'query': query, 'variables': variables},
        headers=headers
    )
    if response.status_code == 200:
        result = response.json()
        if "errors" in result:
            raise Exception(f"GraphQL query failed: {result['errors']}")
        return result
    else:
        raise Exception(f"Query failed with status code {response.status_code}: {response.text}")

def get_repository_and_category_ids(repo_name, pat, category_name="Weekly Reports"):
    """Gets the repository and discussion category IDs using the GraphQL API."""
    owner, name = repo_name.split('/')
    query = """
    query GetRepoAndCategory($owner: String!, $name: String!) {
      repository(owner: $owner, name: $name) {
        id
        discussionCategories(first: 10) {
          nodes {
            id
            name
          }
        }
      }
    }
    """
    variables = {"owner": owner, "name": name}
    result = _run_graphql_query(query, variables, pat)
    
    repo_id = result["data"]["repository"]["id"]
    category_id = None
    for category in result["data"]["repository"]["discussionCategories"]["nodes"]:
        if category["name"] == category_name:
            category_id = category["id"]
            break
            
    if not category_id:
        # Fallback to the first category if the named one isn't found
        categories = result["data"]["repository"]["discussionCategories"]["nodes"]
        if categories:
            fallback_category = categories[0]
            category_id = fallback_category["id"]
            print(f"Warning: Discussion category '{category_name}' not found. Falling back to '{fallback_category['name']}'.")
        else:
            raise Exception(f"No discussion categories found in the repository.")
        
    return repo_id, category_id

def create_discussion(repo_name, title, body, pat, category_name="Weekly Reports"):
    """Creates a new GitHub Discussion using the GraphQL API."""
    print("---")
    print("Creating GitHub Discussion via GraphQL...")
    try:
        repo_id, category_id = get_repository_and_category_ids(repo_name, pat, category_name)
        print(f"Found Repository ID: {repo_id}")
        print(f"Found Category ID: {category_id} for category '{category_name}'")

        mutation_query = """
        mutation CreateDiscussion($repoId: ID!, $categoryId: ID!, $title: String!, $body: String!) {
          createDiscussion(input: {
            repositoryId: $repoId,
            categoryId: $categoryId,
            title: $title,
            body: $body
          }) {
            discussion {
              url
            }
          }
        }
        """
        variables = {
            "repoId": repo_id,
            "categoryId": category_id,
            "title": title,
            "body": body
        }

        result = _run_graphql_query(mutation_query, variables, pat)
        discussion_url = result["data"]["createDiscussion"]["discussion"]["url"]
        print(f"Successfully created GitHub Discussion: {discussion_url}")
        return True

    except Exception as e:
        print(f"An error occurred while creating discussion: {e}")
        return False


def send_slack_notification(webhook_url, channel, message_text, title):
    """Sends a notification to a Slack channel via a webhook."""
    print("---")
    print("Sending Slack notification...")
    try:
        # Slack's mrkdwn format is slightly different from GitHub's.
        # We'll send the title as a main header and the body as the rest of the message.
        payload = {
            "channel": channel,
            "username": "UE Update Tracker",
            "icon_emoji": ":robot_face:",
            "text": f"*{title}*", # Fallback text for notifications
            "blocks": [
                {
                    "type": "header",
                    "text": {
                        "type": "plain_text",
                        "text": title,
                        "emoji": True
                    }
                },
                {
                    "type": "divider"
                },
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": message_text
                    }
                }
            ]
        }
        
        response = requests.post(webhook_url, json=payload)
        response.raise_for_status() # Raise an exception for bad status codes
        print("Successfully sent Slack notification.")
        return True
    except requests.exceptions.RequestException as e:
        print(f"An error occurred while sending Slack notification: {e}")
        return False


def send_discord_notification(webhook_url, message_text, title):
    """Sends a notification to a Discord channel via a webhook."""
    print("---")
    print("Sending Discord notification...")
    try:
        # Discord has a 4096 character limit for embed descriptions.
        # Truncate message_text if it's too long.
        if len(message_text) > 4000:
            message_text = message_text[:4000] + "\n\n... (message truncated)"

        payload = {
            "username": "UE Update Tracker",
            "avatar_url": "https://i.imgur.com/4M34hi2.png", # A simple robot icon
            "embeds": [
                {
                    "title": title,
                    "description": message_text,
                    "color": 3447003,  # A nice blue color, hex #3498db
                    "timestamp": datetime.utcnow().isoformat()
                }
            ]
        }
        
        response = requests.post(webhook_url, json=payload)
        response.raise_for_status()
        print("Successfully sent Discord notification.")
        return True
    except requests.exceptions.RequestException as e:
        print(f"An error occurred while sending Discord notification: {e}")
        return False


def _convert_markdown_to_feishu(text):
    """
    Converts standard Markdown to Feishu-compatible Markdown.
    Feishu cards do not support # headings or > blockquotes.
    Lines inside code blocks are left untouched.
    """
    lines = text.split('\n')
    result = []
    in_code_block = False
    for line in lines:
        stripped = line.lstrip()
        # Track code block boundaries
        if stripped.startswith('```'):
            in_code_block = not in_code_block
            result.append(line)
            continue
        # Don't convert anything inside code blocks
        if in_code_block:
            result.append(line)
            continue
        # Convert headings (# ~ ######) to bold text
        if stripped.startswith('#'):
            level_end = 0
            while level_end < len(stripped) and stripped[level_end] == '#':
                level_end += 1
            if level_end <= 6 and level_end < len(stripped) and stripped[level_end] == ' ':
                heading_text = stripped[level_end + 1:].strip()
                result.append(f'**{heading_text}**')
                continue
        # Convert blockquotes to italic
        if stripped.startswith('> '):
            quote_text = stripped[2:].strip()
            result.append(f'*{quote_text}*')
            continue
        result.append(line)
    return '\n'.join(result)


def send_feishu_notification(webhook_url, message_text, title):
    """Sends a notification to a Feishu (Lark) channel via a webhook."""
    print("---")
    print("Sending Feishu notification...")
    try:
        # Convert standard Markdown to Feishu-compatible format
        feishu_content = _convert_markdown_to_feishu(message_text)
        # Use interactive card message to render Markdown
        payload = {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {
                        "tag": "plain_text",
                        "content": title
                    },
                    "template": "blue"
                },
                "elements": [
                    {
                        "tag": "markdown",
                        "content": feishu_content
                    }
                ]
            }
        }
        
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        response = requests.post(webhook_url, data=body, headers={"Content-Type": "application/json"})
        response.raise_for_status()
        result = response.json()
        if result.get("code") != 0:
            print(f"Feishu API returned an error: {result.get('msg')}")
            return False
        
        print("Successfully sent Feishu notification.")
        return True
    except requests.exceptions.RequestException as e:
        print(f"An error occurred while sending Feishu notification: {e}")
        return False

def send_error_notifications(error_message, notification_config):
    """
    Sends error notifications to all configured channels.
    notification_config is a dict with keys like 'slack_webhook_url', 'slack_channel',
    'discord_webhook_url', 'feishu_webhook_url'.
    """
    title = f"[ERROR] UE Update Tracker - {time.strftime('%Y-%m-%d')}"
    print(f"\n--- Sending error notifications: {title} ---")

    if notification_config.get("slack_webhook_url") and notification_config.get("slack_channel"):
        send_slack_notification(
            notification_config["slack_webhook_url"],
            notification_config["slack_channel"],
            error_message, title)

    if notification_config.get("discord_webhook_url"):
        send_discord_notification(
            notification_config["discord_webhook_url"],
            error_message, title)

    if notification_config.get("feishu_webhook_url"):
        send_feishu_notification(
            notification_config["feishu_webhook_url"],
            error_message, title)


def main():
    """
    Main function to execute the update check.
    """
    print("=============================================")
    print("Starting Unreal Engine Update Check Script")
    print("=============================================")
    
    # --- API Setup ---
    print("\n--- 1. Setting up APIs ---")
    pat = os.environ.get("UE_REPO_PAT")
    deepseek_api_key = os.environ.get("DEEPSEEK_API_KEY")
    
    if not pat:
        sys.exit("FATAL: UE_REPO_PAT environment variable not set.")
    print("UE_REPO_PAT found.")
        
    if not deepseek_api_key:
        sys.exit("FATAL: DEEPSEEK_API_KEY environment variable not set.")
    print("DEEPSEEK_API_KEY found.")
    
    try:
        print("Initializing GitHub client...")
        github_client = Github(auth=Auth.Token(pat))
        print("GitHub client initialized.")
        
        deepseek_model_name = os.environ.get("DEEPSEEK_MODEL", "deepseek-v4-flash")
        print(f"Configuring DeepSeek API with model: {deepseek_model_name}...")
        ai_client = OpenAI(api_key=deepseek_api_key, base_url="https://api.deepseek.com")
        print("DeepSeek API configured.")
    except Exception as e:
        sys.exit(f"FATAL: Failed to initialize APIs: {e}")

    # --- Notification Target Check ---
    print("\n--- 2. Checking Notification Targets ---")
    discussion_repo_name = os.environ.get("DISCUSSION_REPO")
    discussion_repo_pat = os.environ.get("DISCUSSION_REPO_PAT")
    slack_webhook_url = os.environ.get("SLACK_WEBHOOK_URL")
    slack_channel = os.environ.get("SLACK_CHANNEL")
    discord_webhook_url = os.environ.get("DISCORD_WEBHOOK_URL")
    feishu_webhook_url = os.environ.get("FEISHU_WEBHOOK_URL")

    has_discussion_target = discussion_repo_name and discussion_repo_pat
    has_slack_target = slack_webhook_url and slack_channel
    has_discord_target = discord_webhook_url
    has_feishu_target = feishu_webhook_url

    if not has_discussion_target and not has_slack_target and not has_discord_target and not has_feishu_target:
        sys.exit("FATAL: No notification target is configured. Please set at least one of the following: DISCUSSION_REPO/DISCUSSION_REPO_PAT, SLACK_WEBHOOK_URL/SLACK_CHANNEL, DISCORD_WEBHOOK_URL, or FEISHU_WEBHOOK_URL.")
    
    # Build notification config for error reporting
    notification_config = {
        "slack_webhook_url": slack_webhook_url,
        "slack_channel": slack_channel,
        "discord_webhook_url": discord_webhook_url,
        "feishu_webhook_url": feishu_webhook_url,
    }

    print("Notification target(s) configured correctly.")
    if has_discussion_target:
        print("- GitHub Discussion is enabled.")
    if has_slack_target:
        print("- Slack Notification is enabled.")
    if has_discord_target:
        print("- Discord Notification is enabled.")
    if has_feishu_target:
        print("- Feishu Notification is enabled.")

    try:
        _run_main_pipeline(
            github_client, ai_client, deepseek_model_name,
            has_discussion_target, discussion_repo_name, discussion_repo_pat,
            has_slack_target, slack_webhook_url, slack_channel,
            has_discord_target, discord_webhook_url,
            has_feishu_target, feishu_webhook_url,
        )
    except Exception as e:
        tb = traceback.format_exc()
        print(f"\nFATAL: Unhandled exception: {e}\n{tb}")
        error_message = f"Script failed with an unhandled exception:\n\n```\n{tb}```"
        send_error_notifications(error_message, notification_config)
        sys.exit(1)

    # --- Finish ---
    print("\n=============================================")
    print("Update Check Script Finished")
    print("=============================================")


def _run_main_pipeline(
    github_client, ai_client, deepseek_model_name,
    has_discussion_target, discussion_repo_name, discussion_repo_pat,
    has_slack_target, slack_webhook_url, slack_channel,
    has_discord_target, discord_webhook_url,
    has_feishu_target, feishu_webhook_url,
):
    """Core pipeline logic. Raises on failure so main() can catch and notify."""

    print("\n--- 3. Fetching Commits ---")
    raw_limit = os.environ.get("COMMIT_SCAN_LIMIT")
    raw_start = os.environ.get("COMMIT_RANGE_START")
    raw_end = os.environ.get("COMMIT_RANGE_END")
    limit = int(raw_limit) if raw_limit else None
    start = parse_utc(raw_start) if raw_start else None
    end = parse_utc(raw_end) if raw_end else None
    if limit is not None and (limit <= 0 or start or end):
        raise ValueError("Use either a positive commit scan limit or a date range.")
    if end and (start is None or end <= start):
        raise ValueError("The historical end time must follow its start time.")

    repository = github_client.get_repo(UE_REPO_NAME)
    tip = repository.get_branch(UE_BRANCH).commit
    continuous = not (limit or end)
    checkpoint = None
    if continuous:
        tracker = Github(auth=Auth.Token(os.environ["GITHUB_TOKEN"])).get_repo(os.environ["GITHUB_REPOSITORY"])
        checkpoints, state_sha = read_checkpoint(tracker)
        checkpoint = checkpoints.get(UE_BRANCH)
        if start and checkpoint:
            raise ValueError(f"A checkpoint already exists for {UE_BRANCH}. Use both dates to backfill.")

    new_commits = fetch_commit_range(repository, tip, checkpoint, start, end, limit)
    print(f"Found {len(new_commits)} new commits on {UE_BRANCH}.")

    # --- Process Commits ---
    print("\n--- 4. Analyzing New Commits ---")
    important_commits = [commit for commit in new_commits if filter_commit(commit)]
    print(f"Found {len(important_commits)} potentially important commits to analyze.")

    if important_commits:
        publish_report(
            ai_client, deepseek_model_name, important_commits, start, end,
            has_discussion_target, discussion_repo_name, discussion_repo_pat,
            has_slack_target, slack_webhook_url, slack_channel,
            has_discord_target, discord_webhook_url,
            has_feishu_target, feishu_webhook_url,
        )

    if continuous:
        fingerprint = commit_fingerprint(tip)
        if checkpoint is None or checkpoint["fingerprint"] != fingerprint:
            save_checkpoint(tracker, checkpoints, state_sha, {
                "fingerprint": fingerprint,
                "committed_at": tip.commit.committer.date.isoformat(),
            })


def publish_report(
    ai_client, deepseek_model_name, important_commits, start, end,
    has_discussion_target, discussion_repo_name, discussion_repo_pat,
    has_slack_target, slack_webhook_url, slack_channel,
    has_discord_target, discord_webhook_url,
    has_feishu_target, feishu_webhook_url,
):
    print("\n--- 5. Generating and Sending Report ---")
    report_language = os.environ.get("REPORT_LANGUAGE", "Chinese")
    print(f"Report language set to: {report_language}")
    report_body = analyze_commits_in_bulk(ai_client, deepseek_model_name, important_commits, report_language)
    
    if not report_body:
        raise RuntimeError("Failed to generate report from AI. No content returned.")

    if end:
        report_title = f"Unreal Engine Weekly Report Backfill - {start:%Y-%m-%d} to {end:%Y-%m-%d} UTC"
    else:
        report_title = f"Unreal Engine Weekly Report - {time.strftime('%Y-%m-%d')}"
    failed_deliveries = []
    
    # --- 5a. Post to GitHub Discussion ---
    if has_discussion_target:
        print("\n--- 5a. Posting to GitHub Discussion ---")
        discussion_category = os.environ.get("DISCUSSION_CATEGORY", "Weekly Reports")
        print(f"Attempting to post to repository '{discussion_repo_name}' in category: '{discussion_category}'")
        if not create_discussion(discussion_repo_name, report_title, report_body, discussion_repo_pat, category_name=discussion_category):
            failed_deliveries.append("GitHub Discussions")
    else:
        print("\n--- 5a. GitHub Discussion target not configured. Skipping. ---")

    # --- 5b. Post to Slack ---
    if has_slack_target:
        print("\n--- 5b. Posting to Slack ---")
        if not send_slack_notification(slack_webhook_url, slack_channel, report_body, report_title):
            failed_deliveries.append("Slack")
    else:
        print("\n--- 5b. Slack target not configured. Skipping. ---")

    # --- 5c. Post to Discord ---
    if has_discord_target:
        print("\n--- 5c. Posting to Discord ---")
        if not send_discord_notification(discord_webhook_url, report_body, report_title):
            failed_deliveries.append("Discord")
    else:
        print("\n--- 5c. Discord target not configured. Skipping. ---")

    # --- 5d. Post to Feishu ---
    if has_feishu_target:
        print("\n--- 5d. Posting to Feishu ---")
        if not send_feishu_notification(feishu_webhook_url, report_body, report_title):
            failed_deliveries.append("Feishu")
    else:
        print("\n--- 5d. Feishu target not configured. Skipping. ---")

    if failed_deliveries:
        raise RuntimeError(f"Report delivery failed for: {', '.join(failed_deliveries)}")


if __name__ == "__main__":
    main()
