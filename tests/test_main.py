import importlib.util
import json
import os
import sys
import types
import unittest
from unittest import mock
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class FakeGithubException(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def load_main_module():
    requests_module = types.ModuleType("requests")
    requests_module.post = lambda *args, **kwargs: None
    sys.modules.setdefault("requests", requests_module)

    github_module = types.ModuleType("github")
    github_module.Github = object
    github_module.Auth = types.SimpleNamespace(Token=lambda token: token)
    sys.modules.setdefault("github", github_module)

    github_exception_module = types.ModuleType("github.GithubException")
    github_exception_module.GithubException = FakeGithubException
    sys.modules.setdefault("github.GithubException", github_exception_module)

    openai_module = types.ModuleType("openai")
    openai_module.OpenAI = object
    sys.modules.setdefault("openai", openai_module)

    spec = importlib.util.spec_from_file_location(
        "update_tracker_main", ROOT / "scripts" / "main.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeDeepSeekClient:
    def __init__(self):
        self.calls = []
        self.chat = types.SimpleNamespace(
            completions=types.SimpleNamespace(create=self._create)
        )

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        return types.SimpleNamespace(
            choices=[
                types.SimpleNamespace(
                    message=types.SimpleNamespace(content="generated report")
                )
            ]
        )


def make_commit():
    return types.SimpleNamespace(
        sha="abcdef1234567890",
        html_url="https://github.example/commit/abcdef1",
        commit=types.SimpleNamespace(message="Add Nanite renderer update"),
        parents=[],
        files=[
            types.SimpleNamespace(filename="Engine/Source/Runtime/Renderer/File.cpp")
        ],
    )


class CommitRangeTests(unittest.TestCase):
    def setUp(self):
        self.main = load_main_module()

    def test_saved_tip_is_used_as_the_base_of_the_full_comparison(self):
        repository = mock.Mock()
        base = types.SimpleNamespace(sha="a" * 40)
        tip = types.SimpleNamespace(sha="b" * 40)
        commits = [mock.sentinel.older_merged_commit, tip]
        repository.get_commits.return_value = [base]
        repository.compare.return_value = types.SimpleNamespace(
            status="ahead", total_commits=2, commits=iter(commits)
        )
        checkpoint = {
            "fingerprint": self.main.commit_fingerprint(base),
            "committed_at": "2026-11-09T00:16:22+00:00",
        }

        actual = self.main.fetch_commit_range(repository, tip, checkpoint, None, None, None)

        self.assertEqual(actual, commits)
        self.assertNotIn(base.sha, checkpoint.values())
        repository.compare.assert_called_once_with(base.sha, tip.sha, comparison_commits_per_page=100)

    def test_historical_ranges_share_only_one_inclusive_edge(self):
        start = self.main.parse_utc("2026-11-09T00:16:22Z")
        end = self.main.parse_utc("2026-11-16T00:16:22Z")
        before = start - self.main.timedelta(seconds=1)
        after = end + self.main.timedelta(seconds=1)
        commits = [
            types.SimpleNamespace(commit=types.SimpleNamespace(committer=types.SimpleNamespace(date=timestamp)))
            for timestamp in [after, end, start, before]
        ]
        repository = mock.Mock()
        repository.get_commits.return_value = commits
        tip = types.SimpleNamespace(sha="a" * 40)

        actual = self.main.fetch_commit_range(repository, tip, None, start, end, None)

        self.assertEqual(actual, [commits[1]])
        repository.get_commits.assert_called_once_with(sha=tip.sha, since=before, until=after)

    def test_incomplete_comparison_fails(self):
        repository = mock.Mock()
        base = types.SimpleNamespace(sha="a" * 40)
        repository.get_commits.return_value = [base]
        repository.compare.return_value = types.SimpleNamespace(
            status="ahead", total_commits=251, commits=[mock.sentinel.commit] * 250
        )
        tip = types.SimpleNamespace(sha="b" * 40)
        checkpoint = {
            "fingerprint": self.main.commit_fingerprint(base),
            "committed_at": "2026-11-09T00:16:22+00:00",
        }

        with self.assertRaisesRegex(RuntimeError, "complete commit range"):
            self.main.fetch_commit_range(repository, tip, checkpoint, None, None, None)

    def test_initial_catchup_excludes_commits_before_start_on_all_merged_branches(self):
        start = self.main.parse_utc("2026-12-01T14:54:27Z")
        before = start - self.main.timedelta(seconds=1)
        after = start + self.main.timedelta(seconds=1)
        commits = [
            types.SimpleNamespace(commit=types.SimpleNamespace(committer=types.SimpleNamespace(date=timestamp)))
            for timestamp in [after, start, before]
        ]
        repository = mock.Mock()
        repository.get_commits.return_value = commits
        tip = types.SimpleNamespace(sha="b" * 40)

        actual = self.main.fetch_commit_range(repository, tip, None, start, None, None)

        self.assertEqual(actual, [commits[0]])
        repository.get_commits.assert_called_once_with(sha=tip.sha, since=before)
        repository.compare.assert_not_called()


class CheckpointPipelineTests(unittest.TestCase):
    def test_missing_state_branch_is_initializable(self):
        main = load_main_module()
        repository = mock.Mock()
        repository.get_contents.side_effect = FakeGithubException(404, "No commit found for the ref report-state")

        self.assertEqual(main.read_checkpoint(repository), ({}, None))

        repository.get_contents.side_effect = FakeGithubException(403, "Resource not accessible")
        with self.assertRaises(FakeGithubException):
            main.read_checkpoint(repository)

    def test_only_successful_continuous_publication_advances_checkpoint(self):
        main = load_main_module()
        client = mock.Mock()
        older_commit = make_commit()
        older_commit.sha = "0123456789abcdef"
        older_commit.commit.committer = types.SimpleNamespace(date=main.parse_utc("2026-11-09T00:16:22Z"))
        tip = make_commit()
        tip.commit.committer = types.SimpleNamespace(date=main.parse_utc("2026-12-01T14:54:27Z"))
        client.get_repo.return_value.get_branch.return_value.commit = tip
        options = {
            "GITHUB_TOKEN": "test-token",
            "GITHUB_REPOSITORY": "owner/tracker",
            "COMMIT_SCAN_LIMIT": "",
            "COMMIT_RANGE_START": "",
            "COMMIT_RANGE_END": "",
            "REPORT_LANGUAGE": "Chinese",
        }
        args = (client, mock.sentinel.ai, "model", False, None, None, False, None, None, False, None, True, "webhook")

        with (
            mock.patch.dict(os.environ, options),
            mock.patch.object(main, "Github") as github,
            mock.patch.object(main, "read_checkpoint", return_value=({}, None)),
            mock.patch.object(main, "fetch_commit_range", side_effect=[[older_commit, tip], [older_commit, tip], [tip]]),
            mock.patch.object(main, "analyze_commits_in_bulk", return_value="report") as analyze,
            mock.patch.object(main, "send_feishu_notification", side_effect=[False, True, True]) as send,
            mock.patch.object(main, "save_checkpoint") as save,
        ):
            with self.assertRaisesRegex(RuntimeError, "Feishu"):
                main._run_main_pipeline(*args)
            save.assert_not_called()
            analyze.reset_mock()
            send.reset_mock()

            main._run_main_pipeline(*args)
            analyze.assert_called_once_with(mock.sentinel.ai, "model", [older_commit, tip], "Chinese")
            send.assert_called_once_with("webhook", "report", mock.ANY)
            save.assert_called_once_with(github.return_value.get_repo.return_value, {}, None, {
                "fingerprint": main.commit_fingerprint(tip),
                "committed_at": "2026-12-01T14:54:27+00:00",
            })

            save.reset_mock()
            with mock.patch.dict(os.environ, {"COMMIT_SCAN_LIMIT": "1"}):
                main._run_main_pipeline(*args)
            save.assert_not_called()


class AnalyzeCommitsTests(unittest.TestCase):
    def test_feishu_sends_one_utf8_card_for_a_combined_report(self):
        main = load_main_module()
        report = "### 渲染\n\n材质更新\n\n### 编辑器\n\n蓝图更新"
        with mock.patch.object(main.requests, "post") as post:
            post.return_value.json.return_value = {"code": 0}

            self.assertTrue(main.send_feishu_notification("https://example.invalid/hook", report, "UE 更新汇总"))

        post.assert_called_once()
        payload = post.call_args.kwargs["data"]
        self.assertIn("材质更新".encode("utf-8"), payload)
        markdown = json.loads(payload)["card"]["elements"][0]["content"]
        self.assertIn("蓝图更新", markdown)
        self.assertEqual(post.call_args.kwargs["headers"], {"Content-Type": "application/json"})

    def test_analyze_commits_uses_deepseek_chat_completion_response_text(self):
        main = load_main_module()
        client = FakeDeepSeekClient()

        report = main.analyze_commits_in_bulk(
            client, "deepseek-v4-flash", [make_commit()], "Chinese"
        )

        self.assertEqual(report, "generated report")
        self.assertEqual(len(client.calls), 1)
        call = client.calls[0]
        self.assertEqual(call["model"], "deepseek-v4-flash")
        self.assertFalse(call["stream"])
        self.assertEqual(call["messages"][0]["role"], "user")
        prompt = call["messages"][0]["content"]
        self.assertIn("Chinese", prompt)
        self.assertIn("abcdef1", prompt)
        self.assertIn("Add Nanite renderer update", prompt)
        self.assertIn("Engine/Source/Runtime/Renderer/File.cpp", prompt)

    def test_analyze_commits_defaults_to_chinese_report_language(self):
        main = load_main_module()
        client = FakeDeepSeekClient()

        main.analyze_commits_in_bulk(client, "deepseek-v4-flash", [make_commit()])

        prompt = client.calls[0]["messages"][0]["content"]
        self.assertIn("Chinese", prompt)
        self.assertNotIn("Japanese", prompt)


class BranchConfigurationTests(unittest.TestCase):
    def test_default_branch_is_ue6_main(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("UE_BRANCH", None)
            main = load_main_module()

        self.assertEqual(main.UE_BRANCH, "ue6-main")

    def test_env_branch_overrides_default(self):
        with mock.patch.dict(os.environ, {"UE_BRANCH": "release"}, clear=False):
            main = load_main_module()

        self.assertEqual(main.UE_BRANCH, "release")

    def test_workflow_passes_branch_variable_to_script(self):
        workflow = (ROOT / ".github" / "workflows" / "main.yml").read_text(
            encoding="utf-8"
        )

        self.assertIn("UE_BRANCH:", workflow)
        self.assertIn("vars.UE_BRANCH || 'ue6-main'", workflow)


if __name__ == "__main__":
    unittest.main()
