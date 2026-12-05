#!/usr/bin/env python3
"""Offline unit tests for route_search.py."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import route_search as rs


class RouteSearchTests(unittest.TestCase):
    def setUp(self):
        self._orig_env = os.environ.copy()
        for k in list(os.environ):
            if k.startswith(("DEEPSEEK_", "EXA_", "TAVILY_", "SEARCH_PROVIDER_OVERRIDE")):
                os.environ.pop(k, None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._orig_env)

    def test_override_and_order(self):
        os.environ["SEARCH_PROVIDER_OVERRIDE"] = " EXA "
        order, warns = rs.build_provider_order("search", "default", None, False)
        self.assertEqual(order, ["exa", "deepseek", "tavily"])
        self.assertEqual(warns, [])

        os.environ["SEARCH_PROVIDER_OVERRIDE"] = "unknown_engine"
        order, warns = rs.build_provider_order("search", "default", None, False)
        self.assertEqual(order, ["deepseek", "tavily", "exa"])
        self.assertEqual(warns, ["invalid_SEARCH_PROVIDER_OVERRIDE_ignored"])

        # Explicit --provider wins over env override
        os.environ["SEARCH_PROVIDER_OVERRIDE"] = "exa"
        order, warns = rs.build_provider_order("search", "default", "tavily", True)
        self.assertEqual(order, ["tavily"])

    def test_no_keys_returns_clean_error(self):
        args = rs.build_parser().parse_args(["search", "hello"])
        res = rs.execute_search(args)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "no_configured_providers")

    def test_deepseek_long_query_skips_to_tavily(self):
        os.environ["DEEPSEEK_API_KEY"] = "sk-test"
        os.environ["TAVILY_API_KEY_1"] = "tvly-test"
        long_q = "x" * 130
        args = rs.build_parser().parse_args(["search", long_q])
        with mock.patch.object(rs, "_call_tavily_search", return_value=(True, {"results": [{"url": "https://a.com"}]}, None)) as m_tav:
            res = rs.execute_search(args)
        self.assertTrue(res["ok"])
        self.assertEqual(res["provider"], "tavily")
        self.assertEqual(res["attempts"][0]["reason"], "query_too_long_for_deepseek")
        m_tav.assert_called_once()

    def test_deepseek_low_rerank_triggers_supplement(self):
        os.environ["DEEPSEEK_API_KEY"] = "sk-test"
        os.environ["TAVILY_API_KEY"] = "tvly-test"
        args = rs.build_parser().parse_args(["search", "rare topic"])
        ds_data = {"results": [{"url": "https://d.com", "rerank_score": 1.2}]}
        tv_data = {"results": [{"url": "https://t.com"}]}
        with mock.patch.object(rs, "_call_deepseek_search", return_value=(True, ds_data, None)), \
             mock.patch.object(rs, "_call_tavily_search", return_value=(True, tv_data, None)):
            res = rs.execute_search(args)
        self.assertTrue(res["ok"])
        self.assertEqual(res["provider"], "deepseek")
        self.assertIn("supplement", res)
        self.assertEqual(res["supplement"]["provider"], "tavily")

    def test_deepseek_exact_1_5_does_not_supplement(self):
        os.environ["DEEPSEEK_API_KEY"] = "sk-test"
        os.environ["TAVILY_API_KEY"] = "tvly-test"
        args = rs.build_parser().parse_args(["search", "exact score"])
        ds_data = {"results": [{"url": "https://d.com", "rerank_score": 1.5}]}
        with mock.patch.object(rs, "_call_deepseek_search", return_value=(True, ds_data, None)), \
             mock.patch.object(rs, "_call_tavily_search") as m_tav:
            res = rs.execute_search(args)
        self.assertTrue(res["ok"])
        self.assertNotIn("supplement", res)
        m_tav.assert_not_called()

    def test_exa_tools_cache_avoids_second_list_tools(self):
        with tempfile.TemporaryDirectory() as td:
            cache_file = Path(td) / "exa_cache.json"
            os.environ["EXA_TOOLS_CACHE_FILE"] = str(cache_file)
            fake_list = json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "result": {"tools": [{"name": "web_search_exa", "inputSchema": {"properties": {"query": {}, "numResults": {}}}}]},
            })
            with mock.patch.object(rs, "_run_subprocess", return_value=(0, fake_list, "", False)) as m_sub:
                tools1, err1 = rs._load_exa_tools(10.0)
                tools2, err2 = rs._load_exa_tools(10.0)
            self.assertIsNone(err1)
            self.assertIsNone(err2)
            self.assertEqual(len(tools1), 1)
            self.assertEqual(tools1, tools2)
            # Only called once because second load hit cache!
            m_sub.assert_called_once()

    def test_fetch_403_stops_without_bypass(self):
        os.environ["DEEPSEEK_API_KEY"] = "sk-test"
        os.environ["TAVILY_API_KEY"] = "tvly-test"
        args = rs.build_parser().parse_args(["fetch", "https://paywalled.example/a"])
        with mock.patch.object(rs, "_call_deepseek_fetch", return_value=(False, None, "permission_or_paywall")), \
             mock.patch.object(rs, "_call_tavily_fetch") as m_tav:
            res = rs.execute_fetch(args)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "permission_or_paywall")
        m_tav.assert_not_called()

    def test_status_env_never_leaks_keys(self):
        os.environ["DEEPSEEK_API_KEY"] = "SUPER_SECRET_KEY_12345"
        os.environ["SEARCH_PROVIDER_OVERRIDE"] = "deepseek"
        res = rs.execute_status_env()
        dumped = json.dumps(res)
        self.assertNotIn("SUPER_SECRET_KEY_12345", dumped)
        self.assertTrue(res["configured"]["deepseek"])
        self.assertFalse(res["configured"]["exa"])


if __name__ == "__main__":
    unittest.main()
