from pathlib import Path
from tempfile import TemporaryDirectory
import io
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch
from urllib.error import HTTPError

import isolated_env  # Clears private profile settings; keep above package imports.
from netnewswire_feed_booster.cli import build_parser, main, normalize_legacy_webpage_command
from netnewswire_feed_booster.subscription_history import SubscriptionHistoryStore
from netnewswire_feed_booster.feed_health import EMPTY, GONE, FeedHealth
from netnewswire_feed_booster.feed_validation import FeedValidationResult
from netnewswire_feed_booster.feed_store import FeedStore, Source
from netnewswire_feed_booster.opml import write_opml
from netnewswire_feed_booster.bridge_health import STATUS_FEED_TITLE


EMPTY_NETNEWSWIRE_OPML = """<?xml version="1.0" encoding="UTF-8"?>
<opml version="2.0">
  <head><title>NetNewsWire Export</title></head>
  <body></body>
</opml>
"""
NTS_SHOW_HTML = (
    "<script>window._REACT_STATE_ = "
    '{"show":{"name":"Fixture Signal","description":"Monthly show",'
    '"show_alias":"fixture-signal","episodes":[{"name":"Fixture Signal",'
    '"description":"Latest episode","episode_alias":"fixture-signal-1st-july-2026",'
    '"show_alias":"fixture-signal","broadcast":"2026-07-01T21:00:00+00:00",'
    '"audio_sources":[{"url":"https://soundcloud.com/example/fixture-signal",'
    '"source":"soundcloud"}]}]}};</script>'
)
WEBPAGE_RECIPE_HTML = """
<div data-elementor-type="loop-item">
  <h2>July 2, 2026</h2>
  <h2><a href="https://hydefm.com/archive/fixture-show/">Fixture show</a></h2>
</div>
"""


class CliTests(unittest.TestCase):
    def test_non_ascii_titles_do_not_collide_in_manual_or_youtube_adds(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"

            with redirect_stdout(io.StringIO()):
                main(
                    [
                        "--data",
                        str(data_path),
                        "add",
                        "--title",
                        "\u03a9\u03bc\u03ad\u03b3\u03b1 \u03a3\u03ae\u03bc\u03b1",
                        "--feed-url",
                        "https://feeds.example.com/one.rss",
                    ]
                )
                main(
                    [
                        "--data",
                        str(data_path),
                        "add",
                        "--title",
                        "\ud14c\uc2a4\ud2b8 \uc2e0\ud638",
                        "--feed-url",
                        "https://feeds.example.com/two.rss",
                    ]
                )
                main(
                    [
                        "--data",
                        str(data_path),
                        "subscribe-youtube",
                        "UCfirst",
                        "--title",
                        "\u0625\u0634\u0627\u0631\u0629 \u062a\u062c\u0631\u064a\u0628\u064a\u0629",
                    ]
                )
                main(
                    [
                        "--data",
                        str(data_path),
                        "subscribe-youtube",
                        "UCsecond",
                        "--title",
                        "\ud14c\uc2a4\ud2b8 \uc2e0\ud638",
                    ]
                )

            sources = FeedStore(data_path).sources()

        self.assertEqual(len(sources), 4)
        self.assertEqual(len({source.id for source in sources}), 4)
        self.assertTrue(all(source.id.startswith("source-") for source in sources))
        self.assertEqual(
            {source.feed_url for source in sources},
            {
                "https://feeds.example.com/one.rss",
                "https://feeds.example.com/two.rss",
                "https://www.youtube.com/feeds/videos.xml?channel_id=UCfirst",
                "https://www.youtube.com/feeds/videos.xml?channel_id=UCsecond",
            },
        )

    def test_non_ascii_title_ids_do_not_expose_feed_url_tokens(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            with redirect_stdout(io.StringIO()):
                main(
                    [
                        "--data",
                        str(data_path),
                        "add",
                        "--title",
                        "\u0e2a\u0e31\u0e0d\u0e0d\u0e32\u0e13",
                        "--feed-url",
                        "https://example.modal.run/feeds/private-token/generated/source.rss",
                    ]
                )

            source = FeedStore(data_path).sources()[0]

        self.assertTrue(source.id.startswith("source-"))
        self.assertNotIn("private-token", source.id)

    def test_subscribe_youtube_keeps_a_substack_that_shares_its_title(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            store = FeedStore(data_path)
            store.add_or_update(
                Source(
                    id="shared-name",
                    title="Shared Name",
                    feed_url="https://sharedname.substack.com/feed",
                    site_url="https://sharedname.substack.com",
                    kind="substack",
                    profiles=["test-user"],
                    groups=["Substack"],
                )
            )
            store.save()

            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                main(["--data", str(data_path), "subscribe-youtube", "UCsharedname", "--title", "Shared Name", "--profile", "test-user"])

            sources = {source.id: source for source in FeedStore(data_path).sources()}

        self.assertEqual(set(sources), {"shared-name", "shared-name-2"})
        self.assertEqual(sources["shared-name"].kind, "substack")
        self.assertEqual(sources["shared-name"].feed_url, "https://sharedname.substack.com/feed")
        self.assertEqual(sources["shared-name-2"].kind, "youtube")
        self.assertEqual(
            sources["shared-name-2"].feed_url,
            "https://www.youtube.com/feeds/videos.xml?channel_id=UCsharedname",
        )

    def test_source_specific_commands_default_to_the_adapter_folder(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"

            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                main(
                    [
                        "--data",
                        str(data_path),
                        "subscribe-youtube",
                        "UCdefault",
                        "--title",
                        "Default Feed",
                    ]
                )
                main(
                    [
                        "--data",
                        str(data_path),
                        "subscribe-youtube",
                        "UCfolder",
                        "--title",
                        "Folder Feed",
                        "--group",
                        "My Video Folder",
                    ]
                )
                main(
                    [
                        "--data",
                        str(data_path),
                        "subscribe-youtube",
                        "UCroot",
                        "--title",
                        "Root Feed",
                        "--group",
                        "",
                    ]
                )

            sources = {source.id: source for source in FeedStore(data_path).sources()}

        self.assertEqual(sources["default-feed"].groups, ["YouTube"])
        self.assertEqual(sources["folder-feed"].groups, ["My Video Folder"])
        self.assertEqual(sources["root-feed"].groups, [])

    def test_default_adapter_folder_is_announced_on_stderr(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            stderr = io.StringIO()

            with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                main(
                    [
                        "--data",
                        str(data_path),
                        "subscribe-youtube",
                        "UCnotice",
                        "--title",
                        "Notice Feed",
                    ]
                )

        message = stderr.getvalue()
        self.assertIn("--group", message)
        self.assertIn("YouTube", message)

    def _subscribe_nts_fixture_show(self, tmp_dir: str, data_path: Path, stderr: io.StringIO) -> None:
        with patch("netnewswire_feed_booster.cli.fetch_text", return_value=NTS_SHOW_HTML), redirect_stdout(
            io.StringIO()
        ), redirect_stderr(stderr):
            main(
                [
                    "--data",
                    str(data_path),
                    "subscribe-nts-show",
                    "https://www.nts.live/shows/fixture-signal",
                    "--out-dir",
                    str(Path(tmp_dir) / "generated"),
                ]
            )

    def test_independent_site_stays_at_the_root_and_names_its_env_override(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            stderr = io.StringIO()

            with patch.dict(os.environ):
                os.environ.pop("RSS_DEFAULT_GROUP_NTS", None)
                self._subscribe_nts_fixture_show(tmp_dir, data_path, stderr)

            sources = FeedStore(data_path).sources()
            message = stderr.getvalue()

        self.assertEqual([source.groups for source in sources], [[]])
        self.assertIn("RSS_DEFAULT_GROUP_NTS", message)

    def test_independent_site_uses_a_configured_group(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"

            with patch.dict(os.environ, {"RSS_DEFAULT_GROUP_NTS": "Online Radio"}):
                self._subscribe_nts_fixture_show(tmp_dir, data_path, io.StringIO())

            sources = FeedStore(data_path).sources()

        self.assertEqual([source.groups for source in sources], [["Online Radio"]])

    def test_configured_group_overrides_the_platform_default(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"

            with patch.dict(os.environ, {"RSS_DEFAULT_GROUP_YOUTUBE": "Video"}), redirect_stdout(
                io.StringIO()
            ), redirect_stderr(io.StringIO()):
                main(
                    [
                        "--data",
                        str(data_path),
                        "subscribe-youtube",
                        "UCconfigured",
                        "--title",
                        "Configured Feed",
                    ]
                )

            source = FeedStore(data_path).source_by_id("configured-feed")

        self.assertEqual(source.groups, ["Video"])

    def test_subscribe_feed_url_defaults_the_folder_from_an_explicit_kind(self) -> None:
        feed = """
        <rss><channel>
          <title>Kind Dispatch</title>
          <link>https://kind-dispatch.substack.com/</link>
          <item><guid>https://kind-dispatch.substack.com/p/one</guid></item>
        </channel></rss>
        """

        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"

            with patch("netnewswire_feed_booster.cli.discover_feed_url", return_value="https://kind-dispatch.substack.com/feed"), patch(
                "netnewswire_feed_booster.cli.fetch_text", return_value=feed
            ), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                main(
                    [
                        "--data",
                        str(data_path),
                        "subscribe-feed-url",
                        "https://kind-dispatch.substack.com/",
                        "--kind",
                        "substack",
                    ]
                )

            sources = FeedStore(data_path).sources()

        self.assertEqual([source.groups for source in sources], [["Substack"]])

    def test_readding_legacy_source_id_migrates_to_a_stable_id(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            store = FeedStore(data_path)
            store.add_or_update(Source(id="source", title="Old", feed_url="https://feeds.example.com/source.rss"))
            store.add_or_update(Source(id="source-123", title="New", feed_url="https://feeds.example.com/source.rss"))

            source = store.source_by_id("source-123")

        self.assertIsNotNone(source)
        self.assertEqual(source.title, "New")

    def test_subscribe_feed_url_skips_custom_domain_alias_with_overlapping_item_ids(self) -> None:
        old_feed = """
        <rss><channel>
          <title>Fixture Dispatch</title>
          <link>https://fixture-dispatch.substack.com/</link>
          <generator>Substack</generator>
          <item><guid>post-123</guid></item>
        </channel></rss>
        """
        new_feed = """
        <rss><channel>
          <title>Fixture Dispatch</title>
          <link>https://dispatch.example/</link>
          <generator>Substack</generator>
          <item><guid>post-123</guid></item>
        </channel></rss>
        """
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            store = FeedStore(data_path)
            store.add_or_update(
                Source(
                    id="fixture-dispatch",
                    title="Fixture Dispatch",
                    feed_url="https://fixture-dispatch.substack.com/feed",
                    site_url="https://fixture-dispatch.substack.com/",
                    kind="substack",
                    profiles=["test-user"],
                )
            )
            store.save()

            def fetch(url):
                return new_feed if url == "https://dispatch.example/feed" else old_feed

            with (
                patch("netnewswire_feed_booster.cli.discover_feed_url", return_value="https://dispatch.example/feed"),
                patch("netnewswire_feed_booster.cli.fetch_text", side_effect=fetch),
                redirect_stdout(io.StringIO()) as stdout,
            ):
                result = main(
                    [
                        "--data",
                        str(data_path),
                        "subscribe-feed-url",
                        "https://dispatch.example/",
                        "--profile",
                        "test-user",
                    ]
                )

            sources = FeedStore(data_path).sources()

        self.assertEqual(result, 0)
        self.assertEqual(len(sources), 1)
        self.assertIn("overlapping stable item IDs", stdout.getvalue())

    def test_subscribe_feed_url_keeps_same_title_on_different_provider(self) -> None:
        incoming_feed = """
        <rss><channel>
          <title>Shared Name</title>
          <link>https://dispatch.example/</link>
          <generator>Substack</generator>
          <item><guid>post-123</guid></item>
        </channel></rss>
        """
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            store = FeedStore(data_path)
            store.add_or_update(
                Source(
                    id="shared-name-podcast",
                    title="Shared Name",
                    feed_url="https://audio.example/feed",
                    site_url="https://audio.example/",
                    kind="podcast",
                    profiles=["test-user"],
                )
            )
            store.save()

            with (
                patch("netnewswire_feed_booster.cli.discover_feed_url", return_value="https://dispatch.example/feed"),
                patch("netnewswire_feed_booster.cli.fetch_text", return_value=incoming_feed),
                redirect_stdout(io.StringIO()),
            ):
                result = main(
                    [
                        "--data",
                        str(data_path),
                        "subscribe-feed-url",
                        "https://dispatch.example/",
                        "--profile",
                        "test-user",
                    ]
                )

            sources = FeedStore(data_path).sources()

        self.assertEqual(result, 0)
        self.assertEqual(len(sources), 2)

    def test_subscribe_feed_url_checks_existing_netnewswire_opml(self) -> None:
        old_feed = """
        <rss><channel>
          <title>Fixture Dispatch</title>
          <link>https://fixture-dispatch.substack.com/</link>
          <generator>Substack</generator>
          <item><guid>post-123</guid></item>
        </channel></rss>
        """
        new_feed = """
        <rss><channel>
          <title>Fixture Dispatch</title>
          <link>https://dispatch.example/</link>
          <generator>Substack</generator>
          <item><guid>post-123</guid></item>
        </channel></rss>
        """
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            opml_path = Path(tmp_dir) / "subscriptions.opml"
            write_opml(
                opml_path,
                [
                    Source(
                        id="fixture-dispatch",
                        title="Fixture Dispatch",
                        feed_url="https://fixture-dispatch.substack.com/feed",
                        site_url="https://fixture-dispatch.substack.com/",
                        kind="substack",
                        profiles=["test-user"],
                    )
                ],
                title="Fixture subscriptions",
            )

            def fetch(url):
                return new_feed if url == "https://dispatch.example/feed" else old_feed

            with (
                patch("netnewswire_feed_booster.cli.discover_feed_url", return_value="https://dispatch.example/feed"),
                patch("netnewswire_feed_booster.cli.fetch_text", side_effect=fetch),
                redirect_stdout(io.StringIO()) as stdout,
            ):
                result = main(
                    [
                        "--data",
                        str(data_path),
                        "subscribe-feed-url",
                        "https://dispatch.example/",
                        "--profile",
                        "test-user",
                        "--against-opml",
                        str(opml_path),
                    ]
                )

            sources = FeedStore(data_path).sources()

        self.assertEqual(result, 0)
        self.assertEqual(sources, [])
        self.assertIn("overlapping stable item IDs", stdout.getvalue())

    def test_subscribe_feed_url_blocks_unconfirmed_same_kind_same_title(self) -> None:
        old_feed = """
        <rss><channel>
          <title>Shared Dispatch</title>
          <link>https://first.example/</link>
          <item><guid>first-post</guid></item>
        </channel></rss>
        """
        new_feed = """
        <rss><channel>
          <title>Shared Dispatch</title>
          <link>https://second.example/</link>
          <item><guid>second-post</guid></item>
        </channel></rss>
        """
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            store = FeedStore(data_path)
            store.add_or_update(
                Source(
                    id="shared-dispatch",
                    title="Shared Dispatch",
                    feed_url="https://first.example/feed",
                    site_url="https://first.example/",
                    kind="website",
                    profiles=["test-user"],
                )
            )
            store.save()

            def fetch(url):
                return new_feed if url == "https://second.example/feed" else old_feed

            with (
                patch("netnewswire_feed_booster.cli.discover_feed_url", return_value="https://second.example/feed"),
                patch("netnewswire_feed_booster.cli.fetch_text", side_effect=fetch),
                redirect_stderr(io.StringIO()) as stderr,
            ):
                result = main(
                    [
                        "--data",
                        str(data_path),
                        "subscribe-feed-url",
                        "https://second.example/",
                        "--profile",
                        "test-user",
                    ]
                )

            sources = FeedStore(data_path).sources()

        self.assertEqual(result, 1)
        self.assertEqual(len(sources), 1)
        self.assertIn("--allow-possible-duplicate", stderr.getvalue())

    def test_set_folder_sets_a_nested_path_and_can_clear_it(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            store = FeedStore(data_path)
            store.add_or_update(
                Source(
                    id="example",
                    title="Example",
                    feed_url="https://example.com/feed.xml",
                    profiles=["test-user"],
                    groups=["Old Folder"],
                )
            )
            store.save()

            with redirect_stdout(io.StringIO()):
                main(["--data", str(data_path), "set-folder", "example", "News", "Example Publisher", "--profile", "test-user"])
                main(["--data", str(data_path), "set-folder", "example", "--profile", "test-user"])

            source = FeedStore(data_path).source_by_id("example")

        self.assertIsNotNone(source)
        self.assertEqual(source.groups, [])

    def test_import_opml_uses_bulk_store_merge(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            opml_path = Path(tmp_dir) / "sources.opml"
            write_opml(
                opml_path,
                [
                    Source(id="first", title="First", feed_url="https://example.com/first.xml", profiles=["fresh"]),
                    Source(id="second", title="Second", feed_url="https://example.com/second.xml", profiles=["fresh"]),
                ],
                title="Import test",
            )

            with patch.object(FeedStore, "add_or_update", side_effect=AssertionError("per-source import is too slow")):
                with redirect_stdout(io.StringIO()):
                    main(["--data", str(data_path), "import-opml", str(opml_path), "--profile", "fresh"])

            self.assertEqual(len(FeedStore(data_path).active_sources("fresh")), 2)

    def test_profile_argument_selects_profile_specific_paths(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            data_path = root / "sources.fresh.json"
            history_path = root / "subscription-history.fresh.json"
            data_path.write_text('{"schema_version": 1, "sources": []}\n', encoding="utf-8")
            history_path.write_text('{"schema_version": 1, "entries": []}\n', encoding="utf-8")

            with (
                patch("netnewswire_feed_booster.cli.default_sources_path", return_value=data_path) as default_data,
                patch("netnewswire_feed_booster.cli.default_subscription_history_path", return_value=history_path) as default_history,
                redirect_stdout(io.StringIO()),
            ):
                main(
                    [
                        "subscribe-substack",
                        "--no-verify",
                        "fixture-letter.example",
                        "--title",
                        "Fixture Letter",
                        "--profile",
                        "fresh",
                    ]
                )

            default_data.assert_called_once_with("fresh", prefer_configured=False)
            default_history.assert_called_once_with("fresh", prefer_configured=False)
            self.assertIsNotNone(FeedStore(data_path).source_by_id("fixture-letter"))

    def test_list_redacts_feed_urls_unless_explicitly_requested(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            store = FeedStore(data_path)
            store.add_or_update(
                Source(
                    id="private-feed",
                    title="Private Feed",
                    feed_url="https://example.modal.run/feeds/secret-token/bandcamp/private-feed.rss",
                    kind="bandcamp",
                    profiles=["test-user"],
                )
            )
            store.save()

            redacted_output = io.StringIO()
            with redirect_stdout(redacted_output):
                main(["--data", str(data_path), "list", "--profile", "test-user"])

            sensitive_output = io.StringIO()
            with redirect_stdout(sensitive_output):
                main(["--data", str(data_path), "list", "--profile", "test-user", "--show-sensitive"])

        self.assertNotIn("secret-token", redacted_output.getvalue())
        self.assertIn("[redacted; use --show-sensitive]", redacted_output.getvalue())
        self.assertIn("secret-token", sensitive_output.getvalue())

    def test_source_commands_do_not_print_urls_or_local_paths_by_default(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            output = io.StringIO()
            with redirect_stdout(output):
                main(
                    [
                        "--data",
                        str(data_path),
                        "subscribe-substack",
                        "--no-verify",
                        "private-token.example",
                        "--title",
                        "Fixture Letter",
                    ]
                )
                main(
                    [
                        "--data",
                        str(data_path),
                        "subscribe-youtube",
                        "UCsecret",
                        "--title",
                        "Fixture Channel",
                    ]
                )

        rendered = output.getvalue()
        self.assertNotIn("private-token.example", rendered)
        self.assertNotIn("UCsecret", rendered)
        self.assertNotIn(tmp_dir, rendered)

    def test_set_status_unsubscribed_records_subscription_history(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            history_path = Path(tmp_dir) / "subscription-history.json"

            with redirect_stdout(io.StringIO()):
                main(
                    [
                        "--data",
                        str(data_path),
                        "--history",
                        str(history_path),
                        "subscribe-substack",
                        "--no-verify",
                        "fixture-letter.example",
                        "--title",
                        "Fixture Letter",
                    ]
                )
                main(
                    [
                        "--data",
                        str(data_path),
                        "--history",
                        str(history_path),
                        "set-status",
                        "fixture-letter",
                        "--status",
                        "unsubscribed",
                        "--reason",
                        "Too noisy",
                    ]
                )

            entries = SubscriptionHistoryStore(history_path).entries()

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].status, "rss_unsubscribed")
        self.assertEqual(entries[0].reason, "Too noisy")

    def test_reconcile_netnewswire_apply_records_missing_active_sources(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            history_path = Path(tmp_dir) / "subscription-history.json"
            opml_path = Path(tmp_dir) / "netnewswire.opml"
            opml_path.write_text(EMPTY_NETNEWSWIRE_OPML, encoding="utf-8")

            with redirect_stdout(io.StringIO()):
                main(
                    [
                        "--data",
                        str(data_path),
                        "--history",
                        str(history_path),
                        "subscribe-youtube",
                        "UC123",
                        "--title",
                        "Video Source",
                    ]
                )

            output = io.StringIO()
            with redirect_stdout(output):
                main(
                    [
                        "--data",
                        str(data_path),
                        "--history",
                        str(history_path),
                        "reconcile-netnewswire",
                        str(opml_path),
                        "--apply",
                    ]
                )

            source = FeedStore(data_path).source_by_id("video-source")
            entries = SubscriptionHistoryStore(history_path).entries()

        self.assertIsNotNone(source)
        self.assertEqual(source.status, "unsubscribed")
        self.assertEqual(len(entries), 1)
        self.assertIn("Applied 1 subscription-history entries", output.getvalue())

    def test_reconcile_netnewswire_matches_hosted_export_by_source_id(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            history_path = Path(tmp_dir) / "subscription-history.json"
            opml_path = Path(tmp_dir) / "netnewswire.opml"
            store = FeedStore(data_path)
            for name in ("subscribed", "dropped"):
                store.add_or_update(
                    Source(
                        id=f"bandcamp-{name}-artist",
                        title=f"Bandcamp: {name.title()} Artist",
                        feed_url=f"file://{tmp_dir}/exports/generated/bandcamp-{name}-artist.rss",
                        site_url=f"https://{name}-artist.example.com/",
                        kind="bandcamp",
                        profiles=["test-user"],
                    )
                )
            store.add_or_update(
                Source(
                    id="direct-fixture",
                    title="Direct Fixture",
                    feed_url="https://feeds.example.com/direct.rss",
                    kind="other",
                    profiles=["test-user"],
                )
            )
            store.save()
            # What a hosted export puts in the reader, plus one bridge feed
            # whose source is gone from the registry.
            write_opml(
                opml_path,
                [
                    Source(
                        id="subscribed",
                        title="Bandcamp: Subscribed Artist",
                        feed_url="https://bridge.example.com/feeds/fixture-token/generated/bandcamp-subscribed-artist.rss",
                    ),
                    Source(
                        id="removed",
                        title="Bandcamp: Removed Artist",
                        feed_url="https://bridge.example.com/feeds/fixture-token/generated/bandcamp-removed-artist.rss",
                    ),
                    Source(
                        id="feed-booster-status",
                        title=STATUS_FEED_TITLE,
                        feed_url="https://bridge.example.com/feeds/fixture-token/status.rss",
                    ),
                    Source(id="direct", title="Direct Fixture", feed_url="https://feeds.example.com/direct.rss"),
                ],
                title="NetNewsWire Export",
            )

            output = io.StringIO()
            with redirect_stdout(output):
                main(
                    [
                        "--data",
                        str(data_path),
                        "--history",
                        str(history_path),
                        "reconcile-netnewswire",
                        str(opml_path),
                        "--profile",
                        "test-user",
                        "--show-sensitive",
                        "--apply",
                    ]
                )

            store = FeedStore(data_path)
            entries = SubscriptionHistoryStore(history_path).entries()

        rendered = output.getvalue()
        self.assertIn("Missing active repo sources from NetNewsWire: 1\n", rendered)
        self.assertIn("MISSING\tbandcamp-dropped-artist\t", rendered)
        self.assertIn("NetNewsWire sources not in repo: 1\n", rendered)
        self.assertIn("\tBandcamp: Removed Artist\thttps://bridge.example.com/feeds/[token]/generated/bandcamp-removed-artist.rss\n", rendered)
        self.assertNotIn("fixture-token", rendered)
        self.assertNotIn(STATUS_FEED_TITLE, rendered)
        self.assertEqual(store.source_by_id("bandcamp-subscribed-artist").status, "active")
        self.assertEqual(store.source_by_id("direct-fixture").status, "active")
        self.assertEqual(store.source_by_id("bandcamp-dropped-artist").status, "unsubscribed")
        self.assertEqual([entry.source_id for entry in entries], ["bandcamp-dropped-artist"])

    def test_reconcile_netnewswire_matches_hosted_ids_only_for_generated_sources(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            opml_path = Path(tmp_dir) / "netnewswire.opml"
            store = FeedStore(data_path)
            # A direct feed has no bridge route, so a bridge URL with its id
            # is not a subscription to it.
            store.add_or_update(
                Source(
                    id="direct-fixture",
                    title="Direct Fixture",
                    feed_url="https://feeds.example.com/direct.rss",
                    kind="other",
                    profiles=["test-user"],
                )
            )
            store.save()
            write_opml(
                opml_path,
                [
                    Source(
                        id="direct",
                        title="Direct Fixture",
                        feed_url="https://bridge.example.com/feeds/fixture-token/generated/direct-fixture.rss",
                    )
                ],
                title="NetNewsWire Export",
            )

            output = io.StringIO()
            with redirect_stdout(output):
                main(["--data", str(data_path), "reconcile-netnewswire", str(opml_path), "--profile", "test-user"])

        rendered = output.getvalue()
        self.assertIn("MISSING\tdirect-fixture\t", rendered)
        self.assertIn("NetNewsWire sources not in repo: 1\n", rendered)
        self.assertIn("Dry run only.", rendered)

    def test_export_opml_can_rewrite_bandcamp_to_hosted_base(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            out_path = Path(tmp_dir) / "feeds.opml"
            store = FeedStore(data_path)
            store.add_or_update(
                Source(
                    id="bandcamp-fixture-artist",
                    title="Bandcamp: Fixture Artist",
                    feed_url="file:///tmp/bandcamp-fixture-artist.rss",
                    site_url="https://fixture-artist.bandcamp.com/",
                    kind="bandcamp",
                    profiles=["test-user"],
                    groups=["Bandcamp Artists"],
                )
            )
            store.save()

            with redirect_stdout(io.StringIO()):
                main(
                    [
                        "--data",
                        str(data_path),
                        "export-opml",
                        "--profile",
                        "test-user",
                        "--out",
                        str(out_path),
                        "--bandcamp-feed-base",
                        "https://example.modal.run",
                        "--bandcamp-feed-token",
                        "secret-token",
                    ]
                )

            rendered = out_path.read_text(encoding="utf-8")

        self.assertIn("https://example.modal.run/feeds/secret-token/generated/bandcamp-fixture-artist.rss", rendered)
        self.assertIn('htmlUrl="https://fixture-artist.bandcamp.com/"', rendered)

    def test_export_opml_requires_token_with_hosted_base(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            out_path = Path(tmp_dir) / "feeds.opml"
            store = FeedStore(data_path)
            store.add_or_update(
                Source(
                    id="bandcamp-fixture-artist",
                    title="Bandcamp: Fixture Artist",
                    feed_url="file:///tmp/bandcamp-fixture-artist.rss",
                    site_url="https://fixture-artist.bandcamp.com/",
                    kind="bandcamp",
                    profiles=["test-user"],
                    groups=["Bandcamp Artists"],
                )
            )
            store.save()

            stderr = io.StringIO()
            with redirect_stderr(stderr):
                with self.assertRaises(SystemExit):
                    main(
                        [
                            "--data",
                            str(data_path),
                            "export-opml",
                            "--profile",
                            "test-user",
                            "--out",
                            str(out_path),
                            "--bandcamp-feed-base",
                            "https://example.modal.run",
                            "--bandcamp-feed-token",
                            "",
                        ]
                    )

        self.assertIn("--bandcamp-feed-token is required", stderr.getvalue())

    def test_verify_netnewswire_passes_when_current_matches_expected(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            current_path = Path(tmp_dir) / "current.opml"
            expected_path = Path(tmp_dir) / "expected.opml"
            sources = [
                Source(
                    id="bandcamp-fixture-artist",
                    title="Bandcamp: Fixture Artist",
                    feed_url="https://example.modal.run/feeds/secret-token/bandcamp/bandcamp-fixture-artist.rss",
                    site_url="https://fixture-artist.bandcamp.com/",
                    kind="bandcamp",
                    profiles=["test-user"],
                    groups=["Bandcamp Artists"],
                )
            ]
            write_opml(current_path, sources, title="Current")
            write_opml(expected_path, sources, title="Expected")

            output = io.StringIO()
            with redirect_stdout(output):
                result = main(
                    [
                        "--data",
                        str(data_path),
                        "verify-netnewswire",
                        str(current_path),
                        "--expected",
                        str(expected_path),
                        "--profile",
                        "test-user",
                    ]
                )

        self.assertEqual(result, 0)
        self.assertIn("match the hosted OPML export", output.getvalue())

    def test_verify_netnewswire_reports_stale_and_extra_sources(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            current_path = Path(tmp_dir) / "current.opml"
            expected_path = Path(tmp_dir) / "expected.opml"
            store = FeedStore(data_path)
            store.add_or_update(
                Source(
                    id="removed-channel",
                    title="Removed Channel",
                    feed_url="https://www.youtube.com/feeds/videos.xml?channel_id=UCREMOVED",
                    site_url="https://www.youtube.com/channel/UCREMOVED",
                    kind="youtube",
                    status="unsubscribed",
                    profiles=["test-user"],
                )
            )
            store.save()
            expected_sources = [
                Source(
                    id="bandcamp-fixture-artist",
                    title="Bandcamp: Fixture Artist",
                    feed_url="https://example.modal.run/feeds/secret-token/bandcamp/bandcamp-fixture-artist.rss",
                    site_url="https://fixture-artist.bandcamp.com/",
                    kind="bandcamp",
                    profiles=["test-user"],
                    groups=["Bandcamp Artists"],
                ),
                Source(
                    id="nts-fixture-signal",
                    title="NTS: Fixture Signal",
                    feed_url="https://example.modal.run/feeds/secret-token/generated/nts-fixture-signal.rss",
                    site_url="https://www.nts.live/shows/fixture-signal",
                    kind="other",
                    profiles=["test-user"],
                    groups=["NTS"],
                ),
            ]
            current_sources = [
                expected_sources[0],
                Source(
                    id="bandcamp-old-file",
                    title="Bandcamp: Old File",
                    feed_url=f"{Path(tmp_dir, 'exports/generated/bandcamp-old-file.rss').resolve().as_uri()}",
                    kind="bandcamp",
                    profiles=["test-user"],
                ),
                Source(
                    id="bandcamp-tokenless",
                    title="Bandcamp: Tokenless",
                    feed_url="https://example.modal.run/feeds/bandcamp/bandcamp-tokenless.rss",
                    kind="bandcamp",
                    profiles=["test-user"],
                ),
                Source(
                    id="removed-channel",
                    title="Removed Channel",
                    feed_url="https://www.youtube.com/feeds/videos.xml?channel_id=UCREMOVED",
                    kind="youtube",
                    profiles=["test-user"],
                ),
                Source(
                    id="extra-channel",
                    title="Extra Channel",
                    feed_url="https://example.com/feed.xml",
                    kind="website",
                    profiles=["test-user"],
                ),
            ]
            write_opml(current_path, current_sources, title="Current")
            write_opml(expected_path, expected_sources, title="Expected")

            output = io.StringIO()
            with redirect_stdout(output):
                result = main(
                    [
                        "--data",
                        str(data_path),
                        "verify-netnewswire",
                        str(current_path),
                        "--expected",
                        str(expected_path),
                        "--profile",
                        "test-user",
                    ]
                )

        rendered = output.getvalue()
        self.assertEqual(result, 1)
        self.assertIn("missing: 1", rendered)
        self.assertIn("unexpected: 1", rendered)
        self.assertIn("stale_file_generated: 1", rendered)
        self.assertIn("tokenless_modal: 1", rendered)
        self.assertIn("unsubscribed: 1", rendered)

    def test_unsubscribe_exact_matches_multiple_sources(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            history_path = Path(tmp_dir) / "subscription-history.json"
            store = FeedStore(data_path)
            store.add_or_update(
                Source(
                    id="youtube-example",
                    title="Example Channel",
                    feed_url="https://www.youtube.com/feeds/videos.xml?channel_id=UC123",
                    site_url="https://www.youtube.com/channel/UC123",
                    kind="youtube",
                    profiles=["test-user"],
                )
            )
            store.add_or_update(
                Source(
                    id="bandcamp-example",
                    title="Bandcamp: Example",
                    feed_url="file:///tmp/bandcamp-example.rss",
                    site_url="https://example.bandcamp.com",
                    kind="bandcamp",
                    profiles=["test-user"],
                )
            )
            store.save()

            with redirect_stdout(io.StringIO()):
                main(
                    [
                        "--data",
                        str(data_path),
                        "--history",
                        str(history_path),
                        "unsubscribe",
                        "youtube-example",
                        "https://example.bandcamp.com",
                        "--profile",
                        "test-user",
                        "--reason",
                        "Too noisy",
                    ]
                )

            updated = FeedStore(data_path)
            entries = SubscriptionHistoryStore(history_path).entries()

        self.assertEqual(updated.source_by_id("youtube-example").status, "unsubscribed")
        self.assertEqual(updated.source_by_id("bandcamp-example").status, "unsubscribed")
        self.assertEqual(len(entries), 2)

    def test_subscribe_bandcamp_source_adds_artist_and_local_rss(self) -> None:
        artist_html = '''
        <meta property="og:site_name" content="Fixture Artist">
        <ol id="music-grid" data-client-items="[{&quot;art_id&quot;:1463768112,&quot;artist&quot;:&quot;Fixture Artist&quot;,&quot;page_url&quot;:&quot;/album/fixture-record&quot;,&quot;title&quot;:&quot;Fixture Record&quot;,&quot;type&quot;:&quot;album&quot;}]"></ol>
        '''
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            out_dir = Path(tmp_dir) / "bandcamp"
            output = io.StringIO()

            with patch("netnewswire_feed_booster.bandcamp_sources.fetch_text", return_value=artist_html):
                with patch("netnewswire_feed_booster.cli.render_bandcamp_source_rss", return_value="<rss></rss>"):
                    with redirect_stdout(output):
                        main(
                            [
                                "--data",
                                str(data_path),
                                "subscribe-bandcamp-source",
                                "https://fixture-artist.bandcamp.com/",
                                "--group",
                                "Music",
                                "--out-dir",
                                str(out_dir),
                            ]
                        )

            source = FeedStore(data_path).source_by_id("bandcamp-fixture-artist")
            rss_path = out_dir / "bandcamp-fixture-artist.rss"
            rss_exists = rss_path.exists()
            rendered_output = output.getvalue()

        self.assertIsNotNone(source)
        self.assertEqual(source.groups, ["Music"])
        self.assertTrue(rss_exists)
        self.assertNotIn(tmp_dir, rendered_output)
        self.assertNotIn("file://", rendered_output)

    def test_subscribe_bandcamp_source_defaults_to_the_bandcamp_folder(self) -> None:
        artist_html = '''
        <meta property="og:site_name" content="Fixture Artist">
        <ol id="music-grid" data-client-items="[{&quot;art_id&quot;:1463768112,&quot;artist&quot;:&quot;Fixture Artist&quot;,&quot;page_url&quot;:&quot;/album/fixture-record&quot;,&quot;title&quot;:&quot;Fixture Record&quot;,&quot;type&quot;:&quot;album&quot;}]"></ol>
        '''
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            out_dir = Path(tmp_dir) / "bandcamp"

            with patch("netnewswire_feed_booster.bandcamp_sources.fetch_text", return_value=artist_html):
                with patch("netnewswire_feed_booster.cli.render_bandcamp_source_rss", return_value="<rss></rss>"):
                    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                        main(
                            [
                                "--data",
                                str(data_path),
                                "subscribe-bandcamp-source",
                                "https://fixture-artist.bandcamp.com/",
                                "--out-dir",
                                str(out_dir),
                            ]
                        )

            source = FeedStore(data_path).source_by_id("bandcamp-fixture-artist")

        self.assertIsNotNone(source)
        self.assertEqual(source.groups, ["Bandcamp"])

    def test_retitling_a_bandcamp_source_keeps_the_generated_file_named_for_its_id(self) -> None:
        artist_html = '''
        <meta property="og:site_name" content="Fixture Artist">
        <ol id="music-grid" data-client-items="[{&quot;art_id&quot;:1463768112,&quot;artist&quot;:&quot;Fixture Artist&quot;,&quot;page_url&quot;:&quot;/album/fixture-record&quot;,&quot;title&quot;:&quot;Fixture Record&quot;,&quot;type&quot;:&quot;album&quot;}]"></ol>
        '''

        def subscribe(data_path: Path, out_dir: Path, *extra: str) -> None:
            with patch("netnewswire_feed_booster.bandcamp_sources.fetch_text", return_value=artist_html):
                with patch("netnewswire_feed_booster.cli.render_bandcamp_source_rss", return_value="<rss></rss>"):
                    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                        main(
                            [
                                "--data",
                                str(data_path),
                                "subscribe-bandcamp-source",
                                "https://fixture-artist.bandcamp.com/",
                                "--out-dir",
                                str(out_dir),
                                *extra,
                            ]
                        )

        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            out_dir = Path(tmp_dir) / "bandcamp"

            subscribe(data_path, out_dir)
            subscribe(data_path, out_dir, "--title", "Bandcamp: Fixture Artist Alt")

            sources = FeedStore(data_path).sources()
            rss_names = sorted(path.name for path in out_dir.glob("*.rss"))

        self.assertEqual(len(sources), 1)
        source = sources[0]
        self.assertEqual(source.id, "bandcamp-fixture-artist")
        self.assertEqual(source.title, "Bandcamp: Fixture Artist Alt")
        # The hosted bridge seeds and serves <source_id>.rss, so the generated
        # file and the registry must both stay pinned to the id, not the title.
        self.assertEqual(source.feed_url.rsplit("/", 1)[-1], f"{source.id}.rss")
        self.assertEqual(rss_names, [f"{source.id}.rss"])

    def test_set_folder_updates_private_overlay_only_when_requested(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            private_data_path = Path(tmp_dir) / "private-sources.json"
            private_store = FeedStore(private_data_path)
            private_store.add_or_update(
                Source(
                    id="private-source",
                    title="Private Source",
                    feed_url="https://example.com/private.xml",
                    profiles=["test-user"],
                )
            )
            private_store.save()

            with redirect_stdout(io.StringIO()):
                main(
                    [
                        "--data",
                        str(data_path),
                        "--private-data",
                        str(private_data_path),
                        "set-folder",
                        "private-source",
                        "Private Folder",
                        "--profile",
                        "test-user",
                        "--private",
                    ]
                )

            public_source = FeedStore(data_path).source_by_id("private-source")
            private_source = FeedStore(private_data_path).source_by_id("private-source")

        self.assertIsNone(public_source)
        self.assertIsNotNone(private_source)
        self.assertEqual(private_source.groups, ["Private Folder"])

    def test_discover_feed_prints_alternate_feed_url(self) -> None:
        output = io.StringIO()
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            private_data_path = Path(tmp_dir) / "private-sources.json"
            with patch("netnewswire_feed_booster.cli.discover_feed_url", return_value="https://example.com/feed.xml"):
                with redirect_stdout(output):
                    result = main(
                        [
                            "--data",
                            str(data_path),
                            "--private-data",
                            str(private_data_path),
                            "discover-feed",
                            "https://example.com",
                        ]
                    )

        self.assertEqual(result, 0)
        self.assertEqual(output.getvalue().strip(), "https://example.com/feed.xml")

    def test_audit_sources_reports_failures_and_returns_nonzero(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            store = FeedStore(data_path)
            store.add_or_update(
                Source(
                    id="ok-feed",
                    title="OK Feed",
                    feed_url="https://example.com/feed.xml",
                    profiles=["test-user"],
                )
            )
            store.add_or_update(
                Source(
                    id="broken-feed",
                    title="Broken Feed",
                    feed_url="https://example.com/broken",
                    profiles=["test-user"],
                )
            )
            store.save()

            output = io.StringIO()
            with patch(
                "netnewswire_feed_booster.cli.audit_sources",
                return_value=[
                    FeedValidationResult("ok-feed", "OK Feed", "https://example.com/feed.xml", "ok", "rss", "ok"),
                    FeedValidationResult("broken-feed", "Broken Feed", "https://example.com/broken", "error", "html", "not a feed"),
                ],
            ):
                with redirect_stdout(output):
                    result = main(["--data", str(data_path), "audit-sources", "--profile", "test-user"])

        rendered = output.getvalue()
        self.assertEqual(result, 1)
        self.assertIn("ok\trss\tok-feed", rendered)
        self.assertIn("error\thtml\tbroken-feed", rendered)
        self.assertIn("Audited 2 sources; failures: 1", rendered)

    def test_check_feed_health_reports_skips_generated_feeds_and_fails_only_on_problems(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            report_path = Path(tmp_dir) / "tmp" / "feed-health.md"
            store = FeedStore(data_path)
            for source in (
                Source(id="gone-channel", title="Gone Channel", feed_url="https://www.youtube.com/feeds/videos.xml?channel_id=UC1", kind="youtube", profiles=["test-user"]),
                Source(id="empty-artist", title="Empty Artist", feed_url="https://feeds.soundcloud.com/users/1/sounds.rss", profiles=["test-user"]),
                Source(id="bandcamp-label", title="Bandcamp: Label", feed_url="file:///tmp/generated/bandcamp-label.rss", kind="bandcamp", profiles=["test-user"]),
            ):
                store.add_or_update(source)
            store.save()

            checked = []

            gone = FeedHealth("gone-channel", "Gone Channel", "youtube", "YouTube", "https://www.youtube.com/feeds/videos.xml?channel_id=UC1", GONE, 404, detail="HTTP 404")
            empty = FeedHealth("empty-artist", "Empty Artist", "website", "SoundCloud", "https://feeds.soundcloud.com/users/1/sounds.rss", EMPTY, 200)

            def fake_check_feeds(sources, **_kwargs):
                checked.extend(source.id for source in sources)
                return [gone, empty]

            output = io.StringIO()
            with patch("netnewswire_feed_booster.cli.check_feeds", side_effect=fake_check_feeds):
                with redirect_stdout(output):
                    result = main(
                        ["--data", str(data_path), "check-feed-health", "--profile", "test-user", "--report", str(report_path)]
                    )
            report_written = report_path.exists()

            # An empty feed alone is not a problem, so the command passes.
            with patch("netnewswire_feed_booster.cli.check_feeds", return_value=[empty]):
                with redirect_stdout(io.StringIO()):
                    only_empty_result = main(["--data", str(data_path), "check-feed-health", "--profile", "test-user"])

        rendered = output.getvalue()
        self.assertEqual(result, 1)
        self.assertEqual(sorted(checked), ["empty-artist", "gone-channel"])
        self.assertIn("Skipped 1 generated feeds", rendered)
        self.assertIn("gone\tYouTube\tgone-channel", rendered)
        self.assertIn("Problems (1):", rendered)
        self.assertTrue(report_written)
        self.assertEqual(only_empty_result, 0)

    def test_subscribe_webpage_feed_uses_a_registered_recipe(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            data_path = root / "sources.json"
            out_dir = root / "generated"

            with patch(
                "netnewswire_feed_booster.cli.fetch_text",
                return_value=WEBPAGE_RECIPE_HTML,
            ):
                with redirect_stdout(io.StringIO()) as output:
                    result = main(
                        [
                            "--data",
                            str(data_path),
                            "subscribe-webpage-feed",
                            "https://hydefm.com/archives/",
                            "--profile",
                            "trial",
                            "--group",
                            "Radio archives",
                            "--out-dir",
                            str(out_dir),
                        ]
                    )

            source = FeedStore(data_path).source_by_id("radio-hydefm-archives")
            rss = (out_dir / "radio-hydefm-archives.rss").read_text(encoding="utf-8")

        self.assertEqual(result, 0)
        self.assertIsNotNone(source)
        self.assertEqual(source.source, "webpage-local-generated")
        self.assertEqual(source.groups, ["Radio archives"])
        self.assertIn("<title>Fixture show</title>", rss)
        self.assertIn("recipe hydefm-archives", output.getvalue())

    def test_legacy_hydefm_shortcut_routes_through_the_webpage_recipe(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            data_path = root / "sources.json"
            out_dir = root / "generated"

            with patch(
                "netnewswire_feed_booster.cli.fetch_text",
                return_value=WEBPAGE_RECIPE_HTML,
            ):
                with redirect_stdout(io.StringIO()):
                    result = main(
                        [
                            "--data",
                            str(data_path),
                            "subscribe-hydefm-archive",
                            "--profile",
                            "trial",
                            "--out-dir",
                            str(out_dir),
                        ]
                    )

            source = FeedStore(data_path).source_by_id("radio-hydefm-archives")

        self.assertEqual(result, 0)
        self.assertIsNotNone(source)
        self.assertEqual(source.source, "webpage-local-generated")

    def test_legacy_hydefm_shortcut_accepts_argparse_url_forms(self) -> None:
        expected_url = "https://www.hydefm.com/archives/"
        for url_arguments in (
            ["--url", expected_url],
            [f"--url={expected_url}"],
        ):
            with self.subTest(url_arguments=url_arguments):
                normalized = normalize_legacy_webpage_command(
                    ["subscribe-hydefm-archive", *url_arguments]
                )
                args = build_parser().parse_args(normalized)

                self.assertEqual(args.command, "subscribe-webpage-feed")
                self.assertEqual(args.url, expected_url)

    def test_refresh_generated_local_feeds_regenerates_nts_and_webpage_recipes(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            out_dir = Path(tmp_dir) / "generated"
            store = FeedStore(data_path)
            store.add_or_update(
                Source(
                    id="nts-example",
                    title="NTS: Example",
                    feed_url="file:///old/nts-example.rss",
                    site_url="https://www.nts.live/shows/example",
                    kind="other",
                    profiles=["trial"],
                    groups=["NTS"],
                    source="nts-local-generated",
                )
            )
            store.add_or_update(
                Source(
                    id="radio-fixture-archives",
                    title="Fixture Radio Archives",
                    feed_url="file:///old/radio-fixture-archives.rss",
                    site_url="https://radio.example/archives/",
                    kind="other",
                    profiles=["trial"],
                    groups=["Webpage feeds"],
                    source="webpage-local-generated",
                )
            )
            store.save()

            class FakeAdapter:
                hosted_route = "generated"
                allowed_hosts = set()
                allowed_suffixes = set()
                fetches_upstream = True

                def validate(self, _source):
                    return None

                def upstream_url(self, source):
                    return source.site_url

                def render(self, source, _content):
                    return "<rss>nts</rss>" if source.source == "nts-local-generated" else "<rss>webpage</rss>"

                def allowed_hosts_for(self, _source):
                    return self.allowed_hosts

                def allowed_suffixes_for(self, _source):
                    return self.allowed_suffixes

            with patch("netnewswire_feed_booster.cli.adapter_for_source", return_value=FakeAdapter()):
                with patch("netnewswire_feed_booster.cli.fetch_text", return_value="source content"):
                    with redirect_stdout(io.StringIO()):
                        result = main(
                            [
                                "--data",
                                str(data_path),
                                "refresh-generated-local-feeds",
                                "--profile",
                                "trial",
                                "--out-dir",
                                str(out_dir),
                            ]
                        )

            refreshed = FeedStore(data_path)
            nts_rss = (out_dir / "nts-example.rss").read_text(encoding="utf-8")
            webpage_rss = (out_dir / "radio-fixture-archives.rss").read_text(encoding="utf-8")

        self.assertEqual(result, 0)
        self.assertEqual(nts_rss, "<rss>nts</rss>")
        self.assertEqual(webpage_rss, "<rss>webpage</rss>")
        self.assertTrue(refreshed.source_by_id("nts-example").feed_url.endswith("/generated/nts-example.rss"))

    def test_refresh_generated_local_feeds_paces_requests_and_saves_incrementally(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            out_dir = Path(tmp_dir) / "generated"
            store = FeedStore(data_path)
            for index in range(1, 4):
                store.add_or_update(
                    Source(
                        id=f"nts-fixture-{index}",
                        title=f"NTS: Fixture {index}",
                        feed_url=f"file:///old/nts-fixture-{index}.rss",
                        site_url=f"https://www.nts.live/shows/fixture-{index}",
                        kind="other",
                        profiles=["trial"],
                        groups=["NTS"],
                        source="nts-local-generated",
                    )
                )
            store.save()

            class FakeAdapter:
                hosted_route = "generated"
                allowed_hosts = set()
                allowed_suffixes = set()
                fetches_upstream = True

                def validate(self, _source):
                    return None

                def upstream_url(self, source):
                    return source.site_url

                def render(self, source, _content):
                    return f"<rss>{source.id}</rss>"

                def allowed_hosts_for(self, _source):
                    return self.allowed_hosts

                def allowed_suffixes_for(self, _source):
                    return self.allowed_suffixes

            with patch("netnewswire_feed_booster.cli.adapter_for_source", return_value=FakeAdapter()):
                with patch("netnewswire_feed_booster.cli.fetch_text", return_value="source content"):
                    with patch("netnewswire_feed_booster.cli.time.sleep") as sleep_mock:
                        with redirect_stdout(io.StringIO()) as output:
                            result = main(
                                [
                                    "--data",
                                    str(data_path),
                                    "refresh-generated-local-feeds",
                                    "--profile",
                                    "trial",
                                    "--out-dir",
                                    str(out_dir),
                                    "--save-every",
                                    "2",
                                ]
                            )

            refreshed = FeedStore(data_path)
            rendered = output.getvalue()
            rss_files_exist = [(out_dir / f"nts-fixture-{index}.rss").exists() for index in range(1, 4)]

        self.assertEqual(result, 0)
        self.assertEqual(sleep_mock.call_count, 3)
        sleep_mock.assert_called_with(1.0)
        self.assertIn("...progress saved", rendered)
        self.assertTrue(all(rss_files_exist))
        for index in range(1, 4):
            self.assertEqual(refreshed.source_by_id(f"nts-fixture-{index}").feed_url, (out_dir / f"nts-fixture-{index}.rss").resolve().as_uri())

    def test_import_youtube_channel_url_rejects_a_non_youtube_host_before_network_io(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"

            with patch("urllib.request.urlopen") as urlopen:
                with self.assertRaisesRegex(ValueError, "Unsafe fetch URL"):
                    main(
                        [
                            "--data",
                            str(data_path),
                            "import-youtube-channel-url",
                            "https://metadata.example/@fixture-channel",
                        ]
                    )
            urlopen.assert_not_called()

    def test_import_substack_profile_rejects_a_non_substack_host_before_network_io(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"

            with patch("urllib.request.urlopen") as urlopen:
                with self.assertRaisesRegex(ValueError, "Unsafe fetch URL"):
                    main(
                        [
                            "--data",
                            str(data_path),
                            "import-substack-profile",
                            "https://metadata.example/@fixture-reader",
                        ]
                    )
            urlopen.assert_not_called()

    def test_refresh_bandcamp_local_feeds_paces_requests_and_saves_incrementally(self) -> None:
        artist_html = '''
        <meta property="og:site_name" content="Fixture Artist">
        <ol id="music-grid" data-client-items="[{&quot;art_id&quot;:1,&quot;artist&quot;:&quot;Fixture Artist&quot;,&quot;page_url&quot;:&quot;/album/fixture-record&quot;,&quot;title&quot;:&quot;Fixture Record&quot;,&quot;type&quot;:&quot;album&quot;}]"></ol>
        '''
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            out_dir = Path(tmp_dir) / "generated"
            store = FeedStore(data_path)
            for index in range(1, 4):
                store.add_or_update(
                    Source(
                        id=f"bandcamp-fixture-{index}",
                        title=f"Bandcamp: Fixture {index}",
                        feed_url=f"file:///old/bandcamp-fixture-{index}.rss",
                        site_url=f"https://fixture-{index}.bandcamp.com",
                        kind="bandcamp",
                        profiles=["test-user"],
                        groups=["Bandcamp"],
                    )
                )
            store.save()

            with patch("netnewswire_feed_booster.cli.fetch_text", return_value=artist_html):
                with patch("netnewswire_feed_booster.cli.time.sleep") as sleep_mock:
                    with redirect_stdout(io.StringIO()) as output:
                        result = main(
                            [
                                "--data",
                                str(data_path),
                                "refresh-bandcamp-local-feeds",
                                "--profile",
                                "test-user",
                                "--out-dir",
                                str(out_dir),
                                "--save-every",
                                "2",
                            ]
                        )

            refreshed = FeedStore(data_path)
            rendered = output.getvalue()
            rss_files_exist = [(out_dir / f"bandcamp-fixture-{index}.rss").exists() for index in range(1, 4)]
            refreshed_sources = [refreshed.source_by_id(f"bandcamp-fixture-{index}") for index in range(1, 4)]

        self.assertEqual(result, 0)
        self.assertEqual(sleep_mock.call_count, 3)
        sleep_mock.assert_called_with(1.0)
        self.assertIn("...progress saved", rendered)
        self.assertTrue(all(rss_files_exist))
        for source in refreshed_sources:
            self.assertEqual(source.source, "bandcamp-local-generated")

    def test_refresh_bandcamp_local_feeds_pause_seconds_zero_skips_sleep(self) -> None:
        artist_html = '''
        <meta property="og:site_name" content="Fixture Artist">
        <ol id="music-grid" data-client-items="[{&quot;art_id&quot;:1,&quot;artist&quot;:&quot;Fixture Artist&quot;,&quot;page_url&quot;:&quot;/album/fixture-record&quot;,&quot;title&quot;:&quot;Fixture Record&quot;,&quot;type&quot;:&quot;album&quot;}]"></ol>
        '''
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            out_dir = Path(tmp_dir) / "generated"
            store = FeedStore(data_path)
            store.add_or_update(
                Source(
                    id="bandcamp-fixture-1",
                    title="Bandcamp: Fixture 1",
                    feed_url="file:///old/bandcamp-fixture-1.rss",
                    site_url="https://fixture-1.bandcamp.com",
                    kind="bandcamp",
                    profiles=["test-user"],
                    groups=["Bandcamp"],
                )
            )
            store.save()

            with patch("netnewswire_feed_booster.cli.fetch_text", return_value=artist_html):
                with patch("netnewswire_feed_booster.cli.time.sleep") as sleep_mock:
                    with redirect_stdout(io.StringIO()):
                        main(
                            [
                                "--data",
                                str(data_path),
                                "refresh-bandcamp-local-feeds",
                                "--profile",
                                "test-user",
                                "--out-dir",
                                str(out_dir),
                                "--pause-seconds",
                                "0",
                            ]
                        )

        sleep_mock.assert_not_called()

    def test_refresh_bandcamp_local_feeds_stops_at_a_bot_check(self) -> None:
        bot_check_html = "<html><head><title>Client Challenge</title></head><body></body></html>"
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            out_dir = Path(tmp_dir) / "generated"
            store = FeedStore(data_path)
            for index in range(1, 4):
                store.add_or_update(
                    Source(
                        id=f"bandcamp-fixture-{index}",
                        title=f"Bandcamp: Fixture {index}",
                        feed_url=f"file:///old/bandcamp-fixture-{index}.rss",
                        site_url=f"https://fixture-{index}.bandcamp.com",
                        kind="bandcamp",
                        profiles=["test-user"],
                        groups=["Bandcamp"],
                    )
                )
            store.save()

            with patch("netnewswire_feed_booster.cli.fetch_text", return_value=bot_check_html) as fetch_mock:
                with patch("netnewswire_feed_booster.cli.time.sleep"):
                    with redirect_stdout(io.StringIO()) as output:
                        result = main(
                            [
                                "--data",
                                str(data_path),
                                "refresh-bandcamp-local-feeds",
                                "--profile",
                                "test-user",
                                "--out-dir",
                                str(out_dir),
                            ]
                        )

            refreshed = FeedStore(data_path)
            rendered = output.getvalue()

        self.assertEqual(result, 1)
        self.assertEqual(fetch_mock.call_count, 1)
        self.assertIn("STOPPED\tbandcamp-fixture-1\tBandcamp served a bot check", rendered)
        self.assertIn("Stopped early: Bandcamp is answering this network with a bot check.", rendered)
        for index in range(1, 4):
            self.assertEqual(refreshed.source_by_id(f"bandcamp-fixture-{index}").feed_url, f"file:///old/bandcamp-fixture-{index}.rss")

    def _custom_domain_bandcamp_store(self, tmp_dir: str, band_id=4242) -> Path:
        data_path = Path(tmp_dir) / "sources.json"
        store = FeedStore(data_path)
        store.add_or_update(
            Source(
                id="bandcamp-fixture-storefront",
                title="Bandcamp: Fixture Storefront",
                feed_url="file:///old/bandcamp-fixture-storefront.rss",
                site_url="https://music.example.com",
                kind="bandcamp",
                profiles=["test-user"],
                groups=["Bandcamp"],
                bandcamp_band_id=band_id,
            )
        )
        store.save()
        return data_path

    def _refresh_bandcamp(self, data_path: Path, out_dir: Path) -> tuple:
        with redirect_stdout(io.StringIO()) as output:
            result = main(
                [
                    "--data",
                    str(data_path),
                    "refresh-bandcamp-local-feeds",
                    "--profile",
                    "test-user",
                    "--out-dir",
                    str(out_dir),
                ]
            )
        return result, output.getvalue()

    def test_refresh_bandcamp_local_feeds_reads_a_custom_domain_storefront_from_its_discography(self) -> None:
        discography = (
            '{"name": "Fixture Storefront", "discography": ['
            '{"item_type": "album", "item_id": 11, "art_id": 101, "title": "Known Record", "release_date": "02 Mar 2024 00:00:00 GMT"},'
            '{"item_type": "track", "item_id": 22, "art_id": 202, "title": "New Single", "release_date": "20 Oct 2026 00:00:00 GMT"}'
            "]}"
        )
        old_feed = (
            '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>Bandcamp: Fixture Storefront</title>'
            "<item><title> - Known Record</title><link>https://music.example.com/album/known-record</link>"
            '<guid isPermaLink="true">https://music.example.com/album/known-record</guid>'
            "<description>Album by . &lt;p&gt;&lt;img src=\"https://f4.bcbits.com/img/a101_10.jpg\" alt=\"\" /&gt;&lt;/p&gt;</description>"
            "</item></channel></rss>"
        )
        with TemporaryDirectory() as tmp_dir:
            data_path = self._custom_domain_bandcamp_store(tmp_dir)
            out_dir = Path(tmp_dir) / "generated"
            out_dir.mkdir()
            (out_dir / "bandcamp-fixture-storefront.rss").write_text(old_feed, encoding="utf-8")

            with patch("netnewswire_feed_booster.cli.fetch_text", side_effect=AssertionError("requested the storefront")):
                with patch("netnewswire_feed_booster.hosted_bandcamp.fetch_text_post", return_value=discography) as post:
                    with patch(
                        "netnewswire_feed_booster.hosted_bandcamp.fetch_text",
                        return_value='{"bandcamp_url": "https://music.example.com/track/new-single"}',
                    ) as lookup:
                        with patch("netnewswire_feed_booster.cli.time.sleep") as sleep_mock:
                            result, rendered = self._refresh_bandcamp(data_path, out_dir)

            rss = (out_dir / "bandcamp-fixture-storefront.rss").read_text(encoding="utf-8")
            refreshed = FeedStore(data_path).source_by_id("bandcamp-fixture-storefront")

        self.assertEqual(result, 0)
        self.assertIn("UPDATED\tbandcamp-fixture-storefront\t2 items", rendered)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(lookup.call_count, 1)
        # One pause before the release lookup, one after the source.
        self.assertEqual(sleep_mock.call_count, 2)
        self.assertIn('<guid isPermaLink="true">https://music.example.com/album/known-record</guid>', rss)
        self.assertIn('<guid isPermaLink="true">https://music.example.com/track/new-single</guid>', rss)
        self.assertIn("<title>Fixture Storefront - Known Record</title>", rss)
        self.assertEqual(refreshed.bandcamp_band_id, 4242)
        self.assertIn("discography", refreshed.notes)

    def test_refresh_bandcamp_local_feeds_stops_at_a_bot_check_from_the_discography_api(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = self._custom_domain_bandcamp_store(tmp_dir)
            out_dir = Path(tmp_dir) / "generated"
            bot_check = "<html><head><title>Client Challenge</title></head></html>"
            with patch("netnewswire_feed_booster.hosted_bandcamp.fetch_text_post", return_value=bot_check):
                with patch("netnewswire_feed_booster.cli.time.sleep"):
                    result, rendered = self._refresh_bandcamp(data_path, out_dir)
            wrote = (out_dir / "bandcamp-fixture-storefront.rss").exists()

        self.assertEqual(result, 1)
        self.assertIn("STOPPED\tbandcamp-fixture-storefront\tBandcamp served a bot check", rendered)
        self.assertFalse(wrote)

    def test_refresh_bandcamp_local_feeds_names_the_fix_for_a_looping_storefront_without_a_band_id(self) -> None:
        loop = HTTPError("https://music.example.com/music", 301, "redirect error that would lead to an infinite loop", None, io.BytesIO())
        self.addCleanup(loop.close)
        with TemporaryDirectory() as tmp_dir:
            data_path = self._custom_domain_bandcamp_store(tmp_dir, band_id=None)
            out_dir = Path(tmp_dir) / "generated"
            with patch("netnewswire_feed_booster.cli.fetch_text", side_effect=loop):
                with patch("netnewswire_feed_booster.cli.time.sleep"):
                    result, rendered = self._refresh_bandcamp(data_path, out_dir)

        self.assertEqual(result, 0)
        self.assertIn("FAILED\tbandcamp-fixture-storefront\tHTTPError", rendered)
        self.assertIn("1 of them are custom-domain storefronts with no Bandcamp band id", rendered)
        self.assertIn("import-bandcamp-following <your fan page URL> --band-ids-only", rendered)

    def test_import_bandcamp_following_band_ids_only_records_ids_and_changes_nothing_else(self) -> None:
        followed = [
            Source(
                id="bandcamp-fixture-storefront",
                title="Bandcamp: Renamed Upstream",
                feed_url="file:///new/bandcamp-fixture-storefront.rss",
                site_url="https://music.example.com/",
                kind="bandcamp",
                profiles=["test-user"],
                groups=["Elsewhere"],
                notes="Queued from your Bandcamp following list",
                bandcamp_band_id=4242,
            ),
            Source(
                id="bandcamp-not-registered",
                title="Bandcamp: Not Registered",
                feed_url="file:///new/bandcamp-not-registered.rss",
                site_url="https://not-registered.bandcamp.com",
                kind="bandcamp",
                profiles=["test-user"],
                bandcamp_band_id=777,
            ),
        ]
        with TemporaryDirectory() as tmp_dir:
            data_path = self._custom_domain_bandcamp_store(tmp_dir, band_id=None)
            before = FeedStore(data_path).source_by_id("bandcamp-fixture-storefront")
            with patch("netnewswire_feed_booster.cli.import_bandcamp_following", return_value=followed) as importer:
                with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors:
                    result = main(
                        [
                            "--data",
                            str(data_path),
                            "import-bandcamp-following",
                            "https://bandcamp.com/fixture-fan",
                            "--profile",
                            "test-user",
                            "--band-ids-only",
                        ]
                    )
            after_store = FeedStore(data_path)
            after = after_store.source_by_id("bandcamp-fixture-storefront")
            source_ids = [source.id for source in after_store.sources()]

        self.assertEqual(result, 0)
        self.assertFalse(importer.call_args.kwargs["include_fans"])
        self.assertIn("Recorded Bandcamp band ids on 1 sources already in the registry. Nothing was added.", output.getvalue())
        self.assertNotIn("No --group given", output.getvalue() + errors.getvalue())
        self.assertEqual(after.bandcamp_band_id, 4242)
        self.assertEqual(source_ids, ["bandcamp-fixture-storefront"])
        for field_name in ("title", "feed_url", "site_url", "groups", "notes", "status", "source"):
            self.assertEqual(getattr(after, field_name), getattr(before, field_name), field_name)

    def test_refresh_plan_leaves_out_bandcamp_when_its_refresh_is_off(self) -> None:
        with TemporaryDirectory() as tmp_dir:
            data_path = Path(tmp_dir) / "sources.json"
            store = FeedStore(data_path)
            # 300 Bandcamp sources exceed the default 240-per-12-hours capacity.
            for index in range(300):
                store.add_or_update(
                    Source(
                        id=f"bandcamp-fixture-{index}",
                        title=f"Bandcamp: Fixture {index}",
                        feed_url=f"file:///old/bandcamp-fixture-{index}.rss",
                        site_url=f"https://fixture-{index}.bandcamp.com",
                        kind="bandcamp",
                        profiles=["test-user"],
                    )
                )
            store.save()
            argv = ["--data", str(data_path), "refresh-plan", "--profile", "test-user"]

            with redirect_stdout(io.StringIO()) as on_output:
                on_result = main(argv)
            with patch.dict(os.environ, {"RSS_BRIDGE_BANDCAMP_REFRESH": "off"}):
                with redirect_stdout(io.StringIO()) as off_output:
                    off_result = main(argv)
            with patch.dict(os.environ, {"RSS_BRIDGE_BANDCAMP_REFRESH": "paused"}):
                with redirect_stderr(io.StringIO()) as bad_output:
                    with self.assertRaises(SystemExit):
                        main(argv)

        self.assertEqual(on_result, 1)
        self.assertIn("bandcamp: 300 sources; first pass 15h; capacity per target interval 240; exceeds capacity", on_output.getvalue())
        self.assertEqual(off_result, 0)
        self.assertIn("bandcamp: 300 sources; refresh off, serving the last cached or deploy-time copy", off_output.getvalue())
        self.assertIn("RSS_BRIDGE_BANDCAMP_REFRESH must be on or off", bad_output.getvalue())


if __name__ == "__main__":
    unittest.main()
