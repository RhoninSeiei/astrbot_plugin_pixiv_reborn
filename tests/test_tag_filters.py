import unittest
from types import SimpleNamespace

from utils.tag import (
    FilterConfig,
    PagedSample,
    filter_illusts_with_reason,
    merge_excluded_tags,
    normalize_excluded_tags,
)


def make_illust(
    *,
    illust_id: int,
    total_bookmarks: int = 0,
    total_view: int = 0,
    like_count=None,
    illust_ai_type: int | None = 0,
    tags=None,
    extra_fields=None,
):
    payload = {
        "id": illust_id,
        "title": f"illust-{illust_id}",
        "user": SimpleNamespace(name="tester"),
        "tags": tags or [],
        "x_restrict": 0,
        "total_bookmarks": total_bookmarks,
        "total_view": total_view,
    }
    if illust_ai_type is not None:
        payload["illust_ai_type"] = illust_ai_type
    if like_count is not None:
        payload["likeCount"] = like_count
    if extra_fields:
        payload.update(extra_fields)
    return SimpleNamespace(**payload)


def make_novel(*, novel_id: int):
    return SimpleNamespace(
        id=novel_id,
        title=f"novel-{novel_id}",
        user=SimpleNamespace(name="tester"),
        tags=[],
        x_restrict=0,
        illust_ai_type=0,
        text_length=1200,
    )


class AutomaticPushExclusionNormalizationTest(unittest.TestCase):
    def test_normalize_automatic_exclusions_accepts_common_separators(self):
        self.assertEqual(
            normalize_excluded_tags(" NTR，悪堕ち、ntr "),
            ["ntr", "悪堕ち"],
        )

    def test_merge_automatic_exclusions_preserves_first_seen_order(self):
        self.assertEqual(
            merge_excluded_tags(["custom", "NTR"], "ntr,悪堕ち"),
            ["custom", "ntr", "悪堕ち"],
        )


class TagFilterThresholdTests(unittest.TestCase):
    def test_paged_sample_limits_objects_and_preserves_totals_and_filter_reasons(self):
        cfg = FilterConfig(r18_mode="过滤 R18", ai_filter_mode="过滤 AI 作品",
                           min_bookmarks=100, show_filter_result=True, return_count=3)
        items = [make_illust(illust_id=i, total_bookmarks=i) for i in range(900)]
        sample = PagedSample(cfg)
        for start in range(0, len(items), 30):
            sample.extend(items[start:start+30])
            self.assertLessEqual(len(sample.items), 3)
        expected, messages = filter_illusts_with_reason(items, cfg)
        self.assertEqual((sample.total, sample.eligible), (900, len(expected)))
        self.assertEqual(sample.messages(), messages)
        self.assertEqual(len({item.id for item in sample.items}), 3)
        self.assertTrue(all(item in expected for item in sample.items))

    def test_filters_bookmarks_views_and_likes(self):
        config = FilterConfig(
            r18_mode="允许 R18",
            ai_filter_mode="显示 AI 作品",
            display_tag_str="阈值测试",
            min_bookmarks=100,
            min_views=1000,
            min_likes=30,
            show_filter_result=False,
        )
        illusts = [
            make_illust(
                illust_id=1, total_bookmarks=200, total_view=5000, like_count=60
            ),
            make_illust(
                illust_id=2, total_bookmarks=80, total_view=5000, like_count=60
            ),
            make_illust(
                illust_id=3, total_bookmarks=200, total_view=800, like_count=60
            ),
            make_illust(
                illust_id=4, total_bookmarks=200, total_view=5000, like_count=10
            ),
        ]

        filtered, messages = filter_illusts_with_reason(illusts, config)

        self.assertEqual([item.id for item in filtered], [1])
        self.assertEqual(messages, [])

    def test_like_threshold_ignores_missing_like_field(self):
        config = FilterConfig(
            r18_mode="允许 R18",
            ai_filter_mode="显示 AI 作品",
            display_tag_str="无点赞字段",
            min_bookmarks=100,
            min_views=1000,
            min_likes=30,
            show_filter_result=False,
        )

        filtered, _ = filter_illusts_with_reason(
            [make_illust(illust_id=1, total_bookmarks=200, total_view=5000)], config
        )

        self.assertEqual([item.id for item in filtered], [1])

    def test_no_result_message_mentions_threshold_reasons(self):
        config = FilterConfig(
            r18_mode="允许 R18",
            ai_filter_mode="显示 AI 作品",
            display_tag_str="无结果提示",
            min_bookmarks=100,
            min_views=1000,
            min_likes=30,
            show_filter_result=True,
        )
        illusts = [
            make_illust(illust_id=1, total_bookmarks=20, total_view=500, like_count=5)
        ]

        filtered, messages = filter_illusts_with_reason(illusts, config)

        self.assertEqual(filtered, [])
        self.assertTrue(any("书签数低于 100" in msg for msg in messages))
        self.assertTrue(any("阅读量低于 1000" in msg for msg in messages))
        self.assertTrue(any("点赞数低于 30" in msg for msg in messages))

    def test_novel_filters_skip_stat_thresholds(self):
        config = FilterConfig(
            r18_mode="允许 R18",
            ai_filter_mode="显示 AI 作品",
            display_tag_str="小说",
            min_bookmarks=1000,
            min_views=10000,
            min_likes=500,
            show_filter_result=False,
            enable_stat_filters=False,
        )

        filtered, _ = filter_illusts_with_reason([make_novel(novel_id=1)], config)

        self.assertEqual([item.id for item in filtered], [1])

    def test_ai_filter_keeps_illust_ai_type_one(self):
        config = FilterConfig(
            r18_mode="允许 R18",
            ai_filter_mode="过滤 AI 作品",
            show_filter_result=False,
        )

        filtered, _ = filter_illusts_with_reason(
            [make_illust(illust_id=1, illust_ai_type=1)], config
        )

        self.assertEqual([item.id for item in filtered], [1])

    def test_ai_filter_removes_illust_ai_type_two(self):
        config = FilterConfig(
            r18_mode="允许 R18",
            ai_filter_mode="过滤 AI 作品",
            show_filter_result=False,
        )

        filtered, _ = filter_illusts_with_reason(
            [make_illust(illust_id=1, illust_ai_type=2)], config
        )

        self.assertEqual(filtered, [])

    def test_ai_filter_reads_camel_case_ai_type(self):
        config = FilterConfig(
            r18_mode="允许 R18",
            ai_filter_mode="过滤 AI 作品",
            show_filter_result=False,
        )

        filtered, _ = filter_illusts_with_reason(
            [
                make_illust(
                    illust_id=1,
                    illust_ai_type=None,
                    extra_fields={"illustAiType": 2},
                )
            ],
            config,
        )

        self.assertEqual(filtered, [])

    def test_ai_filter_falls_back_to_ai_tags(self):
        config = FilterConfig(
            r18_mode="允许 R18",
            ai_filter_mode="过滤 AI 作品",
            show_filter_result=False,
        )

        filtered, _ = filter_illusts_with_reason(
            [make_illust(illust_id=1, tags=[{"name": "AI生成"}])], config
        )

        self.assertEqual(filtered, [])


if __name__ == "__main__":
    unittest.main()
