# Where the evaluation of the query fix stopped (2026-12-07, about 06:05 WITA)

The usage limit was reached in the middle of the final test. Nothing below needs code changes.
The code under test is FROZEN (`code_freeze.json`); do not edit the KIRANA service files before
the steps below are finished, or the hashes will no longer match.

Done:
- `known_after/` : 54 known questions answered by the fixed code (49 direct, 5 by the model).
- `blind_after/` : 30 hidden questions answered by the fixed code. Opus judge round 1 is ingested
  (152 answers, `judge_opus/workflow_outputs/round1_output.json`).
- `blind_before/`: 30 hidden questions answered by the pre-fix snapshot. Complete and verified:
  30 answers (14 direct, 12 by the model, 4 rescued after the model; 757 s), `loaded_from` points
  into `prefix_snapshot`, `new_query_layer_loaded` is false. For comparison the fixed code
  answered 25 directly, 3 by the model, 1 rescue and 1 apology in 291 s.
- `blind_before_INVALID_answered_by_fixed_code/`: a first attempt that must not be used. The test
  script had imported the current code for it (evaluate_readiness.py puts its own backend folder
  first on the import path). The script now points at the snapshot copy and checks which files
  answered.

Left to do, in this order (all commands from `ragas_run/`, with `.venv/Scripts/python.exe -B`):
1. `evaluate_ragas_postfix.py --run blind_after prepare`  -> round 2 (faithfulness verdicts);
   build the workflow args with the scratchpad script `make_judge_args.py <pending_index.json> opus`
   (it is also described in the project memory), run the judge workflow
   (`claude-judge-rerun-round`), `ingest <output> --judge opus`, then `score`.
2. The same two rounds for `--run blind_before` (prepare, judge, ingest, prepare, judge, ingest, score).
3. `evaluate_ragas_postfix.py adjudication-prepare` (114 items in 4 files under
   `postfix_eval/adjudication/`), two Opus adjudicators with the fixed rubric (workflow
   `adjudicate-answer-correctness`, DIR and FILES set to that folder and `index.json`),
   `adjudication-ingest <output> --judge opus`.
4. `evaluate_ragas_postfix.py report` -> `postfix_report.json`: correctness before and after on the
   hidden set (Wilson intervals, McNemar), RAGAS with intervals, the known set as in-sample.

To disclose in the final report:
- the sealing agent's note mentioned three details of hidden cases (agenda number in BA-01,
  9-digit forbidden strings in BM-03, no forbidden claims in BD-05); agenda-number support was
  added later because an independent tester found it missing;
- three rounds of independent testing shaped the fix (126, 131 and 45 fresh questions); the fixes
  after the third round were checked by unit tests and regression files only;
- the first `blind_before` attempt was discarded for the reason above, before any hidden answer
  was looked at;
- all code changes are uncommitted.
