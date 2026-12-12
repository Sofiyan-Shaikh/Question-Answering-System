"""PDF processing and Retrieval-Augmented QA service"""
from collections import OrderedDict
import hashlib
import io
import re
import time
from typing import Dict, List, Any, Optional, Tuple
from pypdf import PdfReader
from rank_bm25 import BM25Okapi
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from .predictor import predictor, _split_into_sentences


class PDFService:
    """Service to parse PDF documents, chunk pages, retrieve candidates, and answer questions."""

    def __init__(self, max_cache_size: int = 32):
        self._doc_cache: OrderedDict[str, Dict[str, Any]] = OrderedDict()
        self._max_cache_size = max_cache_size

    @classmethod
    def _build_retrieval_index(cls, chunks: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Build BM25 + Bigram TF-IDF hybrid retrieval index for chunks."""
        if not chunks:
            return {"bm25": None, "tfidf_vec": None, "tfidf_mat": None, "toc_flags": []}

        tokenized_corpus = []
        clean_texts = []
        toc_flags = []
        for c in chunks:
            raw_text = c["text"]
            body_text = re.sub(r"(?im)^chapter\s+[ivxlc]+\b[^\n]*$", " ", raw_text)
            clean_texts.append(body_text)
            tokens = [t for t in re.findall(r"\w+", body_text.lower()) if t not in cls._STOP_WORDS]
            tokenized_corpus.append(tokens if tokens else ["empty"])
            is_toc = bool(re.search(r"(\.\s*){4,}", raw_text) or raw_text.lower().startswith("contents\n"))
            toc_flags.append(is_toc)

        bm25 = BM25Okapi(tokenized_corpus)
        tfidf_vec = TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True, stop_words="english")
        try:
            tfidf_mat = tfidf_vec.fit_transform(clean_texts)
        except ValueError:
            tfidf_vec = None
            tfidf_mat = None

        return {
            "bm25": bm25,
            "tfidf_vec": tfidf_vec,
            "tfidf_mat": tfidf_mat,
            "toc_flags": toc_flags,
        }

    def _get_cached_doc_bundle(self, file_bytes: bytes) -> Dict[str, Any]:
        """Return cached pages, chunks, and pre-built retrieval index keyed by SHA-256."""
        key = hashlib.sha256(file_bytes).hexdigest()
        if key in self._doc_cache:
            self._doc_cache.move_to_end(key)
            return self._doc_cache[key]

        pages = self.extract_pdf_pages(file_bytes)
        chunks = self.chunk_document(pages) if pages else []
        index = self._build_retrieval_index(chunks)
        bundle = {"pages": pages, "chunks": chunks, "index": index}
        self._doc_cache[key] = bundle
        if len(self._doc_cache) > self._max_cache_size:
            self._doc_cache.popitem(last=False)
        return bundle

    @staticmethod
    def extract_pdf_pages(file_bytes: bytes) -> List[Dict[str, Any]]:
        """
        Extract text from PDF bytes page by page.
        Returns a list of dicts with page_number (1-indexed), text, and char_count.
        """
        reader = PdfReader(io.BytesIO(file_bytes))
        pages_data = []

        for idx, page in enumerate(reader.pages):
            raw_text = page.extract_text() or ""
            # Normalize ligatures, soft hyphens, and curly quotes
            cleaned = (
                raw_text.replace("\ufb01", "fi")
                .replace("\ufb02", "fl")
                .replace("\ufb00", "ff")
                .replace("\ufb03", "ffi")
                .replace("\ufb04", "ffl")
                .replace("\xad", "")
                .replace("\u2018", "'")
                .replace("\u2019", "'")
                .replace("\u201c", '"')
                .replace("\u201d", '"')
            )
            # Rejoin line-break hyphenated words (e.g. "cur-\nriosity" -> "curiosity")
            cleaned = re.sub(r"([a-zA-Z]+)-\s*\n\s*([a-zA-Z]+)", r"\1\2", cleaned)
            # Fix small-caps single-letter gaps (e.g. "O RANGE" -> "ORANGE", "D RINK" -> "DRINK")
            cleaned = re.sub(r"(?<![\w'])([B-HJ-Z])\s+([A-Z]{3,})\b", r"\1\2", cleaned)
            # Clean up whitespace and non-printable characters
            cleaned = re.sub(r"[ \t]+", " ", cleaned)
            cleaned = re.sub(r"\n\s*\n+", "\n\n", cleaned).strip()
            pages_data.append({
                "page_number": idx + 1,
                "text": cleaned,
                "char_count": len(cleaned)
            })

        return pages_data

    _STOP_WORDS = frozenset({
        "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
        "in", "on", "at", "to", "for", "of", "by", "from", "with", "as", "into",
        "and", "or", "but", "not", "do", "does", "did", "have", "has", "had",
        "what", "who", "whom", "whose", "which", "where", "when", "why", "how",
        "this", "that", "these", "those", "it", "its", "he", "him", "his",
        "she", "her", "they", "them", "their", "there", "about", "after", "before",
    })

    @staticmethod
    def chunk_document(
        pages_data: List[Dict[str, Any]],
        chunk_size_words: int = 140,
        overlap_words: int = 35
    ) -> List[Dict[str, Any]]:
        """
        Sentence-aware document chunking: packs complete sentences up to chunk_size_words
        with sentence-level overlap (falling back to word slicing for long run-on blocks),
        plus cross-page bridge chunks.
        """
        chunks = []
        chunk_id = 0
        non_empty_pages = [p for p in pages_data if p.get("text")]

        for idx, p_info in enumerate(non_empty_pages):
            page_num = p_info["page_number"]
            text = p_info["text"]
            words = text.split()
            if len(words) <= chunk_size_words:
                chunks.append({
                    "chunk_id": chunk_id,
                    "page_number": page_num,
                    "text": text
                })
                chunk_id += 1
            else:
                sentences = [s_text for s_text, _, _ in _split_into_sentences(text)]
                if len(sentences) <= 1 or max(len(s.split()) for s in sentences) > chunk_size_words:
                    step = max(1, chunk_size_words - overlap_words)
                    for start_idx in range(0, len(words), step):
                        chunk_words = words[start_idx:start_idx + chunk_size_words]
                        chunks.append({
                            "chunk_id": chunk_id,
                            "page_number": page_num,
                            "text": " ".join(chunk_words)
                        })
                        chunk_id += 1
                        if start_idx + chunk_size_words >= len(words):
                            break
                else:
                    s_idx = 0
                    while s_idx < len(sentences):
                        cur_sents = []
                        cur_words = 0
                        end_idx = s_idx
                        while end_idx < len(sentences):
                            s_words = len(sentences[end_idx].split())
                            if cur_sents and cur_words + s_words > chunk_size_words:
                                break
                            cur_sents.append(sentences[end_idx])
                            cur_words += s_words
                            end_idx += 1

                        chunks.append({
                            "chunk_id": chunk_id,
                            "page_number": page_num,
                            "text": " ".join(cur_sents)
                        })
                        chunk_id += 1
                        if end_idx >= len(sentences):
                            break

                        # Step back by ~overlap_words of complete sentences
                        back_words = 0
                        next_start = end_idx
                        while next_start > s_idx + 1 and back_words < overlap_words:
                            next_start -= 1
                            back_words += len(sentences[next_start].split())
                        s_idx = max(s_idx + 1, next_start)

            # Add cross-page bridge chunk between consecutive non-empty pages
            if idx + 1 < len(non_empty_pages) and overlap_words > 0:
                next_p = non_empty_pages[idx + 1]
                next_words = next_p["text"].split()
                tail_words = words[-overlap_words:]
                head_len = max(1, chunk_size_words - len(tail_words))
                head_words = next_words[:head_len]
                if tail_words and head_words:
                    chunks.append({
                        "chunk_id": chunk_id,
                        "page_number": next_p["page_number"],
                        "text": " ".join(tail_words + head_words)
                    })
                    chunk_id += 1

        return chunks

    @classmethod
    def retrieve_top_chunks(
        cls,
        chunks: List[Dict[str, Any]],
        question: str,
        top_n: int = 8,
        max_per_page: int = 2,
        index: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Retrieve top-n chunks using Hybrid BM25 + Bigram TF-IDF Cosine Similarity
        with stop-word filtering, running-header stripping, and TOC downweighting.
        """
        if not chunks:
            return []

        idx_data = index if index is not None else cls._build_retrieval_index(chunks)
        bm25 = idx_data["bm25"]
        tfidf_vec = idx_data["tfidf_vec"]
        tfidf_mat = idx_data["tfidf_mat"]
        toc_flags = idx_data["toc_flags"]

        raw_q_tokens = re.findall(r"\w+", question.lower())
        query_tokens = [t for t in raw_q_tokens if t not in cls._STOP_WORDS] or raw_q_tokens or ["what"]
        bm25_scores = bm25.get_scores(query_tokens)
        bm25_max = max(float(bm25_scores.max()), 1e-6) if len(bm25_scores) else 1.0

        if tfidf_vec is not None and tfidf_mat is not None:
            q_vec = tfidf_vec.transform([question])
            tfidf_scores = cosine_similarity(q_vec, tfidf_mat).flatten()
            tfidf_max = max(float(tfidf_scores.max()), 1e-6) if len(tfidf_scores) else 1.0
        else:
            tfidf_scores = [0.0] * len(chunks)
            tfidf_max = 1.0

        # Fuse normalized BM25 (0.65) + Bigram TF-IDF (0.35) and penalize TOC chunks
        adjusted = []
        for i, chunk in enumerate(chunks):
            b_norm = float(bm25_scores[i]) / bm25_max
            t_norm = float(tfidf_scores[i]) / tfidf_max
            hybrid_score = 0.65 * b_norm + 0.35 * t_norm
            if toc_flags[i]:
                hybrid_score *= 0.1
            adjusted.append((chunk, hybrid_score))

        # Sort descending and enforce page diversity (at most max_per_page chunks per page)
        adjusted.sort(key=lambda x: x[1], reverse=True)
        top_items = []
        overflow = []
        page_counts: Dict[int, int] = {}
        for chunk, score in adjusted:
            pg = chunk.get("page_number", 0)
            if page_counts.get(pg, 0) < max_per_page:
                top_items.append((chunk, score))
                page_counts[pg] = page_counts.get(pg, 0) + 1
                if len(top_items) >= top_n:
                    break
            else:
                overflow.append((chunk, score))

        if len(top_items) < top_n and overflow:
            top_items.extend(overflow[:top_n - len(top_items)])

        max_score = max((s for _, s in top_items), default=1.0)
        if max_score <= 0:
            max_score = 1.0

        results = []
        for c, s in top_items:
            item = dict(c)
            item["_bm25_norm"] = max(0.0, min(1.0, s / max_score))
            results.append(item)
        return results

    def answer_question_from_pdf(
        self,
        file_bytes: bytes,
        filename: str,
        question: str,
        top_k: int = 1
    ) -> Dict[str, Any]:
        """
        End-to-end PDF QA pipeline:
        1. Extract text and page numbers
        2. Chunk document into passages
        3. Retrieve candidate passages with BM25
        4. Run BERT model on candidates
        5. Return top answer with page citation
        """
        start_time = time.time()
        bundle = self._get_cached_doc_bundle(file_bytes)
        pages = bundle["pages"]
        chunks = bundle["chunks"]
        index = bundle["index"]
        total_pages = len(pages)

        # Check for empty or unscannable PDF
        total_chars = sum(p["char_count"] for p in pages)
        if total_pages == 0 or total_chars == 0 or not chunks:
            exec_time = (time.time() - start_time) * 1000
            return {
                "answer": "",
                "descriptive_answer": None,
                "answers": [],
                "is_answerable": False,
                "confidence_score": 0.0,
                "page_number": None,
                "total_pages": total_pages,
                "matched_passage": None,
                "filename": filename,
                "model_version": predictor.model_version,
                "execution_time_ms": round(exec_time, 2)
            }

        # If document is small (1 page and <= 1200 chars), evaluate directly
        if total_pages == 1 and total_chars <= 1200:
            candidate_chunks = [{"chunk_id": 0, "page_number": 1, "text": pages[0]["text"], "_bm25_norm": 1.0}]
        else:
            candidate_chunks = self.retrieve_top_chunks(chunks, question, top_n=6, max_per_page=6, index=index)

        # Evaluate candidate chunks with the QA predictor
        best_result = None
        best_score = -1.0
        best_page = None
        best_passage = None

        for cand in candidate_chunks:
            chunk_context = cand["text"]
            qa_res = predictor.predict(
                context=chunk_context,
                question=question,
                top_k=top_k
            )

            if qa_res.get("is_answerable"):
                conf = qa_res.get("confidence_score", 0.0)
                bm25_norm = cand.get("_bm25_norm", 0.5)
                combined_score = 0.70 * conf + 0.30 * bm25_norm
                if combined_score > best_score:
                    best_score = combined_score
                    best_result = qa_res
                    best_page = cand["page_number"]
                    best_passage = chunk_context

        exec_time = (time.time() - start_time) * 1000

        if best_result and best_result.get("is_answerable"):
            return {
                "answer": best_result.get("answer", ""),
                "descriptive_answer": best_result.get("descriptive_answer", None),
                "answers": best_result.get("answers", []),
                "is_answerable": True,
                "confidence_score": best_result.get("confidence_score", 0.0),
                "page_number": best_page,
                "total_pages": total_pages,
                "matched_passage": best_passage,
                "filename": filename,
                "model_version": predictor.model_version,
                "execution_time_ms": round(exec_time, 2)
            }

        # If unanswerable
        return {
            "answer": "",
            "descriptive_answer": None,
            "answers": [],
            "is_answerable": False,
            "confidence_score": 0.0,
            "page_number": None,
            "total_pages": total_pages,
            "matched_passage": None,
            "filename": filename,
            "model_version": predictor.model_version,
            "execution_time_ms": round(exec_time, 2)
        }


pdf_service = PDFService()
