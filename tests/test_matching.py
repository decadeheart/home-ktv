import unittest

from ktv_sync.matching import ranked_candidates


def row(identifier, title="歌曲", artist="歌手", duration=None, album=None, **extra):
    return dict(id=identifier, provider="netease", title=title, artist=artist,
                durationMs=duration, album=album, **extra)


class MatchingTests(unittest.TestCase):
    def test_real_translation_and_description_titles(self):
        for played, found, artist in [
            ("那些你很冒险的梦 (Those Were The Days)", "那些你很冒险的梦", "林俊杰"),
            ("Legend (传奇)", "Legend", "歌手"),
            ("MANGATA (一步三摇)", "MANGATA(一步三摇)", "GTR7"),
            ("朋友圈 (要怪就怪我不争气)", "朋友圈", "高宇Slient/#0000FF/Sapling/B.T.M"),
        ]:
            with self.subTest(played=played):
                candidates = [row("match", found, artist)]
                self.assertEqual(ranked_candidates(candidates, {"title": played, "artist": artist}), candidates)

    def test_star_unkind_radio_translation_does_not_choose_remix(self):
        track = {"title": "Star Unkind (Lanfranchi & Farina Radio) (无情之星)",
                 "artist": "2Someone/Lanfranchi/Farina", "durationMs": None}
        candidates = [
            row("512640295", "Star Unkind (Lanfranchi & Farina Remix)", track["artist"], 372271),
            row("512640293", "Star Unkind (Lanfranchi & Farina Radio)", track["artist"], 204277),
            row("unrelated", "Star Unkind", "其他歌手", 204277),
        ]
        self.assertEqual([c["id"] for c in ranked_candidates(candidates, track)], ["512640293"])

    def test_full_collaborator_sets_ignore_order_case_and_whitespace(self):
        track = {"title": "歌", "artist": "高宇 Slient / #0000FF / Sapling / B.T.M"}
        candidates = [row(1, "歌", "Sapling & B.T.M / #0000ff / 高宇Slient"),
                      row(2, "歌", "高宇Slient/Sapling"), row(3, "歌", "另一个歌手")]
        self.assertEqual([c["id"] for c in ranked_candidates(candidates, track)], [1])

    def test_explicit_versions_do_not_fall_back_to_another_recording(self):
        for version in ("Live", "Remix", "伴奏", "纯音乐", "翻唱", "小提琴版", "Piano Version"):
            with self.subTest(version=version):
                candidates = [row(1), row(2, "歌曲 (" + version + ")")]
                requested = {"title": "歌曲 (" + version + ")", "artist": "歌手"}
                self.assertEqual([c["id"] for c in ranked_candidates(candidates, requested)], [2])
                self.assertEqual([c["id"] for c in ranked_candidates(candidates, {"title": "歌曲", "artist": "歌手"})], [1])

    def test_named_remixes_are_distinct(self):
        candidates = [row(1, "歌曲 (Producer A Remix)"), row(2, "歌曲 (Producer B Remix)")]
        result = ranked_candidates(candidates, {"title": "歌曲 (Producer B Remix)", "artist": "歌手"})
        self.assertEqual([c["id"] for c in result], [2])

    def test_opposite_speed_versions_are_distinct(self):
        candidates = [row(1, "歌曲 (Sped Up)"), row(2, "歌曲 (Slowed)")]
        result = ranked_candidates(candidates, {"title": "歌曲 (慢速版)", "artist": "歌手"})
        self.assertEqual([c["id"] for c in result], [2])

    def test_aliases_can_supply_translations_or_actual_version_labels(self):
        candidate = row(1, "Legend", aliases=["传奇"])
        self.assertEqual(ranked_candidates([candidate], {"title": "传奇", "artist": "歌手"}), [candidate])
        violin = row(2, "玫瑰少年", aliases=["小提琴版"])
        self.assertEqual(ranked_candidates([violin], {"title": "玫瑰少年 (小提琴版)", "artist": "歌手"}), [violin])
        self.assertEqual(ranked_candidates([violin], {"title": "玫瑰少年", "artist": "歌手"}), [])

    def test_duration_difference_ranks_before_album_or_exact_title(self):
        track = {"title": "歌曲 (说明)", "artist": "歌手", "durationMs": 200000, "album": "专辑"}
        candidates = [row(1, "歌曲 (说明)", duration=206000, album="专辑"),
                      row(2, duration=201000, album="其他"), row(3, duration=None)]
        self.assertEqual([c["id"] for c in ranked_candidates(candidates, track)], [2, 1, 3])

    def test_same_duration_then_album_exact_title_and_stable_search_order(self):
        track = {"title": "歌曲 (说明)", "artist": "歌手", "durationMs": 200000, "album": "专辑"}
        candidates = [row(1, duration=200000, album="专辑"),
                      row(2, "歌曲 (说明)", duration=200000, album="其他"),
                      row(3, "歌曲 (说明)", duration=200000, album="专辑"),
                      row(4, "歌曲 (说明)", duration=200000, album="专辑")]
        self.assertEqual([c["id"] for c in ranked_candidates(candidates, track)], [3, 4, 1, 2])

    def test_missing_phone_duration_still_selects_and_preserves_provider_order(self):
        track = {"title": "歌曲", "artist": "歌手", "album": "专辑"}
        candidates = [row(1, duration=180000, album="其他"), row(2, duration=250000, album="专辑"),
                      dict(row(3, duration=170000, album="专辑"), provider="lrclib")]
        self.assertEqual([c["id"] for c in ranked_candidates(candidates, track)], [2, 3, 1])

    def test_bad_durations_are_unknown_not_nan_sort_keys_or_exceptions(self):
        invalid = [None, 0, -1, True, "200000", float("nan"), float("inf"), 10 ** 1000]
        for value in invalid:
            with self.subTest(value=type(value).__name__):
                candidates = [row(1, duration=value), row(2, duration=200001)]
                track = {"title": "歌曲", "artist": "歌手", "durationMs": 200000}
                self.assertEqual([c["id"] for c in ranked_candidates(candidates, track)], [2, 1])
                track["durationMs"] = value
                self.assertEqual([c["id"] for c in ranked_candidates(candidates, track)], [1, 2])

    def test_gross_duration_mismatch_is_excluded(self):
        candidates = [row(1, duration=220000), row(2, duration=221000), row(3, duration=400000)]
        result = ranked_candidates(candidates, {"title": "歌曲", "artist": "歌手", "durationMs": 200000})
        self.assertEqual([c["id"] for c in result], [1])

    def test_no_unrelated_song_or_artist_fallback_and_missing_artist_is_not_trusted(self):
        candidates = [row(1, "另一首歌"), row(2, artist="其他歌手")]
        self.assertEqual(ranked_candidates(candidates, {"title": "歌曲", "artist": "歌手"}), [])
        self.assertEqual(ranked_candidates([row(3)], {"title": "歌曲"}), [])

    def test_deduplicates_by_provider_and_id_without_mutation(self):
        first, duplicate = row(1), row("1")
        other = dict(row("1"), provider="lrclib")
        result = ranked_candidates([first, duplicate, other], {"title": "歌曲", "artist": "歌手"})
        self.assertEqual(result, [first, other])
        self.assertIs(result[0], first)
        self.assertNotIn("score", first)

    def test_live_translation_phrase_is_not_automatically_a_live_recording(self):
        candidate = row(1, "活出人生")
        self.assertEqual(ranked_candidates([candidate], {"title": "活出人生 (Live Your Life)", "artist": "歌手"}), [candidate])

    def test_equivalent_brackets_and_live_notation(self):
        candidates = [row(1, "歌曲 - Live"), row(2, "歌曲 (Remix)")]
        result = ranked_candidates(candidates, {"title": "歌曲（现场版）", "artist": "歌手"})
        self.assertEqual([c["id"] for c in result], [1])


if __name__ == "__main__":
    unittest.main()
