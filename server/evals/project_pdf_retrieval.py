"""Offline project search on the two public PDFs identified by the SEU fixture.

Run with python -m server.evals.project_pdf_retrieval. For optional local hybrid
search, --bge-dir accepts a Xenova/bge-small-zh-v1.5 checkout (revision 75c43b0)
with tokenizer.json and onnx/model_quantized.onnx. It requires numpy,
onnxruntime and tokenizers. The default keyword benchmark uses no model.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import unicodedata
from pathlib import Path
from tempfile import TemporaryDirectory

from server.proposal.documents import extract_file
from server.proposal.retrieval import ProjectRetriever
from server.proposal.storage import Store


ROOT = Path(__file__).resolve().parents[2]
RULES = ROOT / "server/evals/fixtures/innovation_research/seu_2026/rules.json"

# Each question has a source file, printed PDF page and a verbatim answer span.
CASES = [
    ("校级 SRTP 项目要达到什么成绩才有申报资格？", "notice", 2, "中期检查成绩优良"),
    ("一个学生可以当几个国省创项目的负责人？", "notice", 2, "作为负责人主持的项目限1项"),
    ("指导教师的职称或学位有什么要求？", "notice", 3, "副高及以上职称或博士学位"),
    ("项目结题最晚在负责人毕业前多久完成？", "notice", 3, "负责人毕业前一学期完成"),
    ("项目经费拨付给谁管理？", "notice", 3, "项目经费将分阶段拨付至项目所属学院"),
    ("校级项目晋级后还认定原来的课外研学分值吗？", "notice", 3, "不再认定课外研学分值"),
    ("学生申报和指导教师审核在哪天截止？", "notice", 4, "申报与审核截止日期：2026年4月20日"),
    ("学院推荐的截止日期是哪天？", "notice", 4, "推荐截止日期：2026年5月9日"),
    ("创新训练项目的团队最多能有几个人？", "guide", 1, "团队不得超过5人"),
    ("项目组的其他成员也要进系统填报吗？", "guide", 2, "其他组员无需进系统填报"),
    ("正式立项后还能改项目名称吗？", "guide", 3, "正式立项后项目名称无法修改"),
    ("拟申报项目级别应该怎么选？", "guide", 3, "统一选择“省级一般”项目"),
    ("添加成员和指导教师时用什么号码查询？", "guide", 3, "输入一卡通号查询"),
    ("填写立项依据和经费预算时必须交附件吗？", "guide", 4, "附件非必需项"),
    ("指导教师登录系统后要选哪个角色？", "guide", 5, "选择“指导教师”角色"),
    ("教师在哪里提交审核意见？", "guide", 6, "输入审核意见后点击提交"),
    ("教师已经审核通过，怎么退回给学生修改？", "guide", 7, "请先点击“取消审核”"),
]

# Written after choosing the ranker; report separately to show paraphrase failures.
PARAPHRASES = [
    ("我们校级项目中期评得一般，还能往国创报吗？", "notice", 2, "中期检查成绩优良"),
    ("大四的同学什么时候之前得把课题做完？", "notice", 3, "负责人毕业前一学期完成"),
    ("钱是直接打给学生，还是学院管？", "notice", 3, "项目经费将分阶段拨付至项目所属学院"),
    ("老师最晚哪一天得把我的申请点通过？", "notice", 4, "申报与审核截止日期：2026年4月20日"),
    ("我们五个同学做创新训练，还能再加一个队友吗？", "guide", 1, "团队不得超过5人"),
    ("我是普通队员，也得登录网站自己填一遍吗？", "guide", 2, "其他组员无需进系统填报"),
    ("申请时那个级别下拉框该点哪一项？", "guide", 3, "统一选择“省级一般”项目"),
    ("老师手滑点了通过，怎么把材料打回来？", "guide", 7, "请先点击“取消审核”"),
]


def compact(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


class BgeEncoder:
    model = "bge-small-zh-v1.5-int8"

    def __init__(self, session, tokenizer, digest: str, prefix: str = ""):
        self.session = session
        self.tokenizer = tokenizer
        self.digest = digest
        self.prefix = prefix

    def revision(self):
        return self.digest

    def embed(self, texts):
        import numpy as np
        vectors = []
        for text in texts:
            tokens = self.tokenizer.encode(self.prefix + text)
            fields = {"input_ids": tokens.ids, "attention_mask": tokens.attention_mask,
                      "token_type_ids": tokens.type_ids}
            inputs = {key.name: np.array([fields[key.name]], dtype=np.int64) for key in self.session.get_inputs()}
            vector = self.session.run(["last_hidden_state"], inputs)[0][0, 0]
            vectors.append((vector / np.linalg.norm(vector)).tolist())
        return vectors


def bge_encoders(directory: Path):
    import onnxruntime as ort
    from tokenizers import Tokenizer
    weights = directory / "onnx/model_quantized.onnx"
    tokens = directory / "tokenizer.json"
    digest = hashlib.sha256(weights.read_bytes()).hexdigest()
    if (digest != "15b717c382bcb518ba457b93ea6850ede7f4f1cd8937454aa06972366cd19bcc" or
            hashlib.sha256(tokens.read_bytes()).hexdigest() != "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26"):
        raise ValueError("Model or tokenizer differs from the pinned BGE fixture.")
    settings = ort.SessionOptions()
    settings.intra_op_num_threads = 2
    settings.inter_op_num_threads = 1
    session = ort.InferenceSession(str(weights), sess_options=settings, providers=["CPUExecutionProvider"])
    tokenizer = Tokenizer.from_file(str(tokens))
    tokenizer.enable_truncation(max_length=512)
    return BgeEncoder(session, tokenizer, digest), BgeEncoder(session, tokenizer, digest, "为这个句子生成表示以用于检索相关文章：")


def evaluate(pdf_dir: Path, cases=CASES, bge_dir: Path | None = None) -> dict:
    sources = json.loads(RULES.read_text())["sources"]
    rows = []
    with TemporaryDirectory() as temp:
        store = Store(temp)
        project_id = store.create_project()["id"]
        # No model revision means deterministic keyword search without network calls.
        document_encoder, query_encoder = bge_encoders(bge_dir) if bge_dir else (object(), object())
        indexer = ProjectRetriever(store, embedder=document_encoder)
        for name in ("notice", "guide"):
            path = pdf_dir / f"{name}.pdf"
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != sources[name]["sha256"]:
                raise ValueError(f"PDF content differs from the published fixture: {path}")
            extracted = extract_file(path.name, data)
            pages = dict(extracted.source_pages or [])
            for _, source, page, quote in cases:
                if source == name and compact(quote) not in compact(pages[f"第 {page} 页"]):
                    raise ValueError(f"Reference quote missing on page {page} of {path.name}: {quote}")
            doc = store.add_document(project_id, path.name, str(path), "official", "application/pdf")
            store.update_document_extraction(doc["id"], extracted.text, "ready", confirmed=True, confirmed_by_user=True)
            indexer.index_document(doc["id"], extracted.text)

        retriever = ProjectRetriever(store, embedder=query_encoder)
        for question, source, page, quote in cases:
            result = retriever.search(project_id, question, top_k=3)
            if bge_dir and result["retrieval_mode"] != "hybrid":
                raise RuntimeError("Hybrid comparison unexpectedly fell back to keyword search.")
            text_rank, page_rank = None, None
            for rank, hit in enumerate(result["results"], 1):
                if hit["source_name"] == f"{source}.pdf" and compact(quote) in compact(hit["text"]):
                    text_rank = text_rank or rank
                    if hit["source_ref"] == f"第 {page} 页":
                        page_rank = rank
                        break
            rows.append({"question": question, "source": source, "page": page, "expected_quote": quote,
                         "returned_locations": [(hit["source_name"], hit["source_ref"]) for hit in result["results"]],
                         "quote_rank": text_rank, "cited_quote_rank": page_rank})
    return {"method": "hybrid_bge_small_zh_int8" if bge_dir else "keyword", "cases": len(rows), "hits": {
        f"{field}@{k}": sum(row[field] is not None and row[field] <= k for row in rows)
        for field in ("quote_rank", "cited_quote_rank") for k in (1, 3)
    }, "questions": rows}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pdf-dir", type=Path, default=ROOT / "outputs/research/seu-2026",
                        help="Folder containing notice.pdf and guide.pdf from the SEU fixture")
    parser.add_argument("--paraphrases", action="store_true", help="Score the separate colloquial question set")
    parser.add_argument("--bge-dir", type=Path, help="Compare with the pinned local BGE ONNX model")
    args = parser.parse_args()
    print(json.dumps(evaluate(args.pdf_dir, PARAPHRASES if args.paraphrases else CASES, args.bge_dir),
                     ensure_ascii=False, indent=2))
