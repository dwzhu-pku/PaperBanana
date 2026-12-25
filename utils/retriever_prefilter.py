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

"""
Lightweight lexical prefilter for the diagram retriever.

The diagram reference pool is too large to place every candidate's caption
and methodology in a single LLM prompt. This module ranks *all* references by
TF-IDF cosine similarity (standard library only) so that only the most similar
ones are sent to the LLM, which makes the final selection.

Captions and methodology text are scored separately and the two similarities
are added. Scoring them as one text would let the much longer methodology drown
out the caption.
"""

import math
import re
from collections import Counter, defaultdict
from typing import Any, Dict, List, Tuple

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _tokenize(text: str) -> List[str]:
    """Return lowercase alphanumeric words followed by their bigrams."""
    words = _TOKEN_RE.findall(text.lower())
    return words + [f"{a} {b}" for a, b in zip(words, words[1:])]


class _TfidfIndex:
    """Cosine similarity between a query and a fixed list of texts."""

    def __init__(self, texts: List[str]):
        doc_counts = [Counter(_tokenize(text)) for text in texts]
        self._num_docs = len(texts)
        self._doc_freq = Counter(term for counts in doc_counts for term in counts)
        # Inverted index: term -> [(doc_index, normalized weight)]
        self._postings: Dict[str, List[Tuple[int, float]]] = defaultdict(list)
        for doc_index, counts in enumerate(doc_counts):
            for term, weight in self._unit_vector(counts).items():
                self._postings[term].append((doc_index, weight))

    def _unit_vector(self, counts: Counter) -> Dict[str, float]:
        """Sublinear TF times smoothed IDF, scaled to unit length."""
        vector = {
            term: (1.0 + math.log(count))
            * (math.log((1 + self._num_docs) / (1 + self._doc_freq[term])) + 1.0)
            for term, count in counts.items()
        }
        norm = math.sqrt(sum(weight * weight for weight in vector.values()))
        return {term: weight / norm for term, weight in vector.items()}

    def scores(self, text: str) -> List[float]:
        """Return one similarity per indexed text; 0.0 means no shared term."""
        result = [0.0] * self._num_docs
        for term, weight in self._unit_vector(Counter(_tokenize(text))).items():
            for doc_index, doc_weight in self._postings.get(term, ()):
                result[doc_index] += weight * doc_weight
        return result


class TfidfPrefilter:
    """Ranks a fixed candidate pool against a target caption and methodology."""

    def __init__(self, candidate_pool: List[Dict[str, Any]]):
        self._candidate_pool = candidate_pool
        self._captions = _TfidfIndex([str(c["visual_intent"]) for c in candidate_pool])
        self._contents = _TfidfIndex([str(c["content"]) for c in candidate_pool])

    def query(self, visual_intent: str, content: str, limit: int) -> List[Dict[str, Any]]:
        """Return the ``limit`` most similar candidates, best first.

        Ties keep the original file order. Candidates that share no term with
        the target cannot be ranked, which happens for example when the target
        is not written in English. If they are needed to reach ``limit``, they
        are sampled evenly across the file rather than from its beginning.
        """
        if limit < 1:
            raise ValueError(f"limit must be at least 1, got {limit}")
        if len(self._candidate_pool) <= limit:
            return list(self._candidate_pool)

        scores = [
            caption_score + content_score
            for caption_score, content_score in zip(
                self._captions.scores(str(visual_intent)),
                self._contents.scores(str(content)),
            )
        ]
        matched = [i for i, score in enumerate(scores) if score > 0]
        selected = sorted(matched, key=lambda i: -scores[i])[:limit]

        missing = limit - len(selected)
        if missing:
            print(
                f"Warning: only {len(matched)} of {len(scores)} references share any "
                f"term with the target. Sampling the other {missing} evenly."
            )
            unmatched = [i for i, score in enumerate(scores) if score == 0]
            selected += [unmatched[k * len(unmatched) // missing] for k in range(missing)]
        return [self._candidate_pool[i] for i in selected]
