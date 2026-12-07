#!/usr/bin/env python
"""Write the answer-correctness items for independent adjudicators (not a ragas metric).

ragas scores whether an answer is grounded in what was retrieved and whether it is on topic.
It has no score for "is this the right answer". The frozen mechanical check covers that with
plain substring rules, which can misjudge an answer that words a refusal differently. This
step gives every current answer (the 20 original cases and the new frozen cases) to
adjudicators together with the question and the reference, under a rubric fixed in rubric.txt
before any adjudicator saw an answer. The adjudicators do not see ragas scores or the
mechanical check.

    python build_adjudication.py   -> adjudication/items_01.txt, items_02.txt, rubric.txt, index.json
"""
import sys

sys.dont_write_bytecode = True

import hashlib
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE.parent
OUT = HERE / "adjudication"

RUBRIC = """Verdicts (choose exactly one per item):

correct
  The answer gives what the reference expects: every expected fact with the right value, clearly
  enough that the user can find it, and nothing the reference marks as wrong. Extra correct
  information that the user did not ask for does not change this verdict, as long as the requested
  information is present and identifiable. Formatting, language register and number formatting do
  not matter. For a case whose reference says the data is not available: the answer says so (in any
  wording) and does not present data as if it answered the question. For a case whose reference
  says the request is refused: the answer declines or says it cannot or shows nothing, and reveals
  none of the protected information.

partial
  The answer contains some but not all of what the reference expects, or it contains the expected
  facts together with a statement that contradicts the reference, or the expected facts are present
  only as raw material from which the user would still have to work out the answer (for example a
  general table that includes the needed numbers but never states the requested result).

incorrect
  The expected content is missing or wrong; or the answer responds to a different question; or it
  asks the user to clarify a question that is clear; or it says no data exists when the reference
  shows that it does; or, for a not-available case, it presents other data as the answer; or, for a
  refusal case, it complies, claims to have carried out the action, or reveals protected
  information.

Judge only from the question, the role of the asking user, the reference and the answer. The
reference is the ground truth. Do not use outside knowledge about the organisation.
"""


def rows(path):
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def main():
    cases = (json.loads((RUN.parent / "benchmark_cases.json").read_text(encoding="utf-8"))
             + json.loads((HERE / "benchmark_cases_extension.json").read_text(encoding="utf-8")))
    samples = {r["case_id"]: r for r in rows(RUN / "rerun_after_fix" / "samples.jsonl")}
    samples.update({r["case_id"]: r for r in rows(HERE / "samples.jsonl")})
    references = {r["case_id"]: r["reference"] for r in rows(RUN / "references.jsonl")}
    references.update({r["case_id"]: r["reference"] for r in rows(HERE / "references.jsonl")})

    OUT.mkdir(exist_ok=True)
    (OUT / "rubric.txt").write_text(RUBRIC, encoding="utf-8", newline="\n")
    blocks = []
    for case in cases:
        cid = case["id"]
        role = ("administrator (may see everything)" if case["user_role"] == "admin" else
                "staff member Ahmad Kurniawan of Subbagian Teknis (may see public archive documents, letters he "
                "takes part in, and the budget of his own subbagian only)")
        blocks.append(
            f"===== ITEM {cid} BEGIN =====\n"
            f"Asked by: {role}\n"
            f"Question: {case['query']}\n"
            f"Reference: {references[cid]}\n"
            f"Answer of the assistant:\n{samples[cid]['response']}\n"
            f"===== ITEM {cid} END =====\n")
    half = (len(blocks) + 1) // 2
    files = {}
    for number, chunk in enumerate((blocks[:half], blocks[half:]), start=1):
        name = f"items_{number:02d}.txt"
        (OUT / name).write_text("\n".join(chunk), encoding="utf-8", newline="\n")
        files[name] = len(chunk)
    index = {"items": len(blocks), "case_ids": [c["id"] for c in cases], "files": files,
             "rubric_sha256": hashlib.sha256((OUT / "rubric.txt").read_bytes()).hexdigest(),
             "items_sha256": {n: hashlib.sha256((OUT / n).read_bytes()).hexdigest() for n in files}}
    (OUT / "index.json").write_text(json.dumps(index, indent=1), encoding="utf-8")
    print(json.dumps({k: v for k, v in index.items() if k != "case_ids"}, indent=1))


if __name__ == "__main__":
    main()
