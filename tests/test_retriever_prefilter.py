# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agents import retriever_agent
from agents.retriever_agent import RetrieverAgent
from utils.retriever_prefilter import TfidfPrefilter


def _item(ref_id, caption="", content=""):
    return {"id": ref_id, "visual_intent": caption, "content": content}


def _filler(count, caption="other", content="other"):
    return [_item(f"filler_{i}", caption, content) for i in range(count)]


def _query_ids(pool, caption="", content="", limit=1):
    return [item["id"] for item in TfidfPrefilter(pool).query(caption, content, limit)]


class RankingTests(unittest.TestCase):
    def test_reference_at_end_of_file_can_rank_first(self):
        pool = _filler(297, "Vision framework", "image classification")
        pool.append(_item("last", "Protein folding framework", "protein structure"))
        ids = _query_ids(pool, "Protein folding framework", "protein structure", 50)
        self.assertEqual(len(ids), 50)
        self.assertEqual(ids[0], "last")

    def test_ties_keep_file_order(self):
        pool = _filler(80, "Agent pipeline", "planning")
        ids = _query_ids(pool, "Agent pipeline", "planning", 10)
        self.assertEqual(ids, [f"filler_{i}" for i in range(10)])

    def test_caption_match_is_not_drowned_out_by_long_content(self):
        words = [f"word{i}" for i in range(500)]
        pool = [
            _item("content", "unrelated", " ".join(words[:250])),
            _item("caption", "alpha beta", "unrelated"),
        ] + _filler(10)
        self.assertEqual(_query_ids(pool, "alpha beta", " ".join(words)), ["caption"])

    def test_content_match_is_not_drowned_out_by_caption(self):
        pool = [
            _item("caption", "alpha beta gamma", "unrelated"),
            _item("content", "unrelated", "graph attention network"),
        ] + _filler(10)
        self.assertEqual(
            _query_ids(pool, "alpha beta delta", "graph attention network"), ["content"]
        )

    def test_rare_term_outranks_common_term(self):
        pool = [
            _item("common", content="model one"),
            _item("rare", content="quasar two"),
        ] + _filler(10, content="model other")
        self.assertEqual(_query_ids(pool, content="model quasar"), ["rare"])

    def test_word_order_matters(self):
        pool = [
            _item("reversed", content="attention graph"),
            _item("same", content="graph attention"),
        ] + _filler(10)
        self.assertEqual(_query_ids(pool, content="graph attention"), ["same"])

    def test_long_reference_has_no_advantage(self):
        noise = " ".join(f"noise{i}" for i in range(100))
        pool = [
            _item("long", content=f"diffusion {noise}"),
            _item("short", content="diffusion"),
        ] + _filler(10)
        self.assertEqual(_query_ids(pool, content="diffusion"), ["short"])


class FallbackTests(unittest.TestCase):
    def setUp(self):
        self.pool = _filler(298, "Overview of our framework", "we propose a model")

    def test_target_without_shared_terms_samples_whole_file(self):
        targets = {
            "no tokens": ("提案手法の全体像", "拡散モデルを用いる"),
            "only unknown tokens": ("MyModel2026 の全体像", "拡散モデルを用いる"),
            "empty": ("", ""),
        }
        for name, (caption, content) in targets.items():
            with self.subTest(name):
                ids = _query_ids(self.pool, caption, content, 50)
                self.assertEqual(len(set(ids)), 50)
                positions = [int(ref_id.split("_")[1]) for ref_id in ids]
                gaps = [b - a for a, b in zip(positions, positions[1:])]
                self.assertEqual(positions[0], 0)
                self.assertTrue(set(gaps) <= {5, 6}, gaps)

    def test_partial_matches_come_first_then_even_sample(self):
        self.pool[250] = _item("match", "MyModel2026 pipeline", "")
        ids = _query_ids(self.pool, "MyModel2026 の全体像", "", 50)
        self.assertEqual(ids[0], "match")
        self.assertEqual(len(set(ids)), 50)
        self.assertGreater(int(ids[-1].split("_")[1]), 280)

    def test_pool_within_limit_is_returned_unchanged(self):
        self.assertEqual(TfidfPrefilter(self.pool).query("x", "x", 298), self.pool)

    def test_non_positive_limit_is_rejected(self):
        with self.assertRaises(ValueError):
            TfidfPrefilter(self.pool).query("x", "x", 0)


class RetrieverAgentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work_dir = Path(tmp.name)
        self.pool = _filler(297, "Vision framework", "image classification")
        self.pool.append(_item("last", "Protein framework", "protein structure"))
        self.prompts = []

        async def fake_call(**kwargs):
            self.prompts.append(kwargs["contents"][0]["text"])
            return ['{"top10_diagrams": ["last"], "top10_plots": ["last"]}']

        patcher = patch.object(
            retriever_agent.generation_utils, "call_model_with_retry_async", fake_call
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write_pool(self, task_name):
        ref_file = self.work_dir / f"data/PaperBananaBench/{task_name}/ref.json"
        ref_file.parent.mkdir(parents=True, exist_ok=True)
        ref_file.write_text(json.dumps(self.pool), encoding="utf-8")

    def _agent(self, task_name):
        self._write_pool(task_name)
        return RetrieverAgent(
            exp_config=SimpleNamespace(
                task_name=task_name,
                main_model_name="model",
                temperature=1.0,
                work_dir=self.work_dir,
            )
        )

    async def _retrieve(self, agent):
        data = {"visual_intent": "Protein framework", "content": "protein structure"}
        result = await agent.process(data)
        self.assertEqual(result["top10_references"], ["last"])
        return re.findall(r"^- (?:Diagram|Plot) ID: (\S+)$", self.prompts[-1], re.M)

    async def test_diagram_prompt_has_prefiltered_candidates(self):
        ids = await self._retrieve(self._agent("diagram"))
        self.assertEqual(len(ids), 50)
        self.assertEqual(ids[0], "last")

    async def test_plot_prompt_has_every_candidate_in_file_order(self):
        ids = await self._retrieve(self._agent("plot"))
        self.assertEqual(ids, [item["id"] for item in self.pool])

    async def test_index_is_reused_until_reference_file_changes(self):
        agent = self._agent("diagram")
        with patch.object(
            retriever_agent, "TfidfPrefilter", wraps=TfidfPrefilter
        ) as build:
            await self._retrieve(agent)
            await self._retrieve(agent)
            self.assertEqual(build.call_count, 1)

            self.pool[-1]["content"] = "protein structure, revised text"
            self._write_pool("diagram")
            await self._retrieve(agent)
            self.assertEqual(build.call_count, 2)
        self.assertIn("revised text", self.prompts[-1])


if __name__ == "__main__":
    unittest.main()
