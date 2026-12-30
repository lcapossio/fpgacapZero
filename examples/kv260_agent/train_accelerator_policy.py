# SPDX-License-Identifier: Apache-2.0
"""Train accelerator acquisition choices using physical Bonsai residuals."""
import argparse
import json
from pathlib import Path
import numpy as np
from sklearn.linear_model import LogisticRegression
from accelerator_investigation import CHOICES, allowed, features, prompt
from debug_fpga_live import Board
from debug_train import tokens

QUESTIONS = {
    "train": {
      ("hp1_wait", "hp3_wait", "hp1_read"): [
        "Investigate stalls in your DDR path.", "Find the memory bottleneck slowing your inference.",
        "Compare response wait on both AXI memory masters.", "Which DDR path is starving the engine?", "How much time do your AXI reads spend waiting for memory?", "Measure the DDR response gaps during inference."],
      ("hp1_read", "hp3_read", "hp1_wait"): [
        "Inspect both memory read transaction streams.", "Show the burst addresses and AXI reads.",
        "Trace HP1 reads and compare the second port.", "Start with the first DDR read channel.", "List read commands from both masters.", "What actual read transactions are issued?"],
      ("hp3_read", "hp1_read", "hp3_wait"): [
        "Start with HP3 read transactions.", "Inspect the second AXI read master first.",
        "Compare the reads, starting with DDR port 3.", "Show me HP3 burst addresses.", "Can you capture HP3 reads?", "Trace HP3 read commands before the first channel."],
      ("hp3_wait", "hp1_wait", "hp3_read"): [
        "Check memory stalls on HP3 first.", "Is the second read channel waiting on responses?",
        "Look for DDR latency on the second port.", "Investigate why HP3 is starved.", "Measure HP3 read response gaps.", "Do HP3 read responses have bubbles?"],
      ("hp1_write", "hp3_write"): [
        "Inspect AXI writes on both ports.", "Trace the write bursts starting on HP1.",
        "Show write addresses and responses.", "Check the first write channel.", "Show me memory write transactions on HP1.", "What AXI writes are taking place on the first port?"],
      ("hp3_write", "hp1_write"): [
        "Trace writes on HP3 first.", "Start with the second port write transactions.",
        "Inspect the HP3 write master.", "Look at second channel write bursts.", "Can you trace the writes on HP3?", "Inspect writing to DDR port HP3."],
    },
    "dev": {
      ("hp1_wait", "hp3_wait", "hp1_read"): ["Why does your accelerator wait for DDR data?"],
      ("hp1_read", "hp3_read", "hp1_wait"): ["Check AXI reads on both masters."],
      ("hp3_read", "hp1_read", "hp3_wait"): ["Capture HP3 read commands before HP1."],
      ("hp3_wait", "hp1_wait", "hp3_read"): ["Check HP3 response bubbles before HP1."],
      ("hp1_write", "hp3_write"): ["Show memory write transactions beginning on HP1."],
      ("hp3_write", "hp1_write"): ["Can you investigate HP3 writes first?"],
    },
    "test": {
      ("hp1_wait", "hp3_wait", "hp1_read"): ["Where does the DDR data path lose cycles?", "Are read responses starving your accelerator?"],
      ("hp1_read", "hp3_read", "hp1_wait"): ["What read bursts are you issuing across the DDR ports?", "Capture both AXI read address channels."],
      ("hp3_read", "hp1_read", "hp3_wait"): ["I want to see HP3 read requests and their addresses.", "Look at HP3 transactions on the read channel."],
      ("hp3_wait", "hp1_wait", "hp3_read"): ["Look for read-data latency on HP3.", "Is HP3 waiting for DDR beats?"],
      ("hp1_write", "hp3_write"): ["Observe HP1 write requests then compare.", "Trace writes to both memory channels, first HP1."],
      ("hp3_write", "hp1_write"): ["Can you examine the write requests of HP3?", "What does HP3 send on its AXI write interface?"],
    }
}

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--host", required=True)
    p.add_argument("--stage", required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--token-port", type=int, default=18567)
    p.add_argument("--reuse", type=Path)
    a = p.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    rows = []
    for split, groups in QUESTIONS.items():
        for sequence, questions in groups.items():
            for question in questions:
                history = []
                for choice in (*sequence, "finish"):
                    rows.append(dict(split=split, question=question, choice=choice, history=list(history)))
                    history.append(dict(choice=choice, matched=True))
    cache = a.out/"residuals.npy"
    dataset = a.out/"dataset.json"
    if cache.exists() and json.loads(dataset.read_text()) != rows:
        raise RuntimeError("Cached training rows differ")
    dataset.write_text(json.dumps(rows, indent=2))
    residuals = list(np.load(cache)) if cache.exists() else []
    reused = {}
    if a.reuse:
        previous = json.loads((a.reuse/"dataset.json").read_text())
        previous_residuals = np.load(a.reuse/"residuals.npy")
        reused = {prompt(r["question"], r["history"]): v for r, v in zip(previous, previous_residuals)}
    board = Board(a.host, a.stage, a.token_port)
    try:
        for i, row in enumerate(rows[len(residuals):], start=len(residuals)):
            text = prompt(row["question"], row["history"])
            if text not in reused:
                reused[text] = board.read(tokens(a.token_port, text))
            residuals.append(reused[text])
            if (i+1) % 5 == 0:
                np.save(cache, np.asarray(residuals))
                print(f"FPGA residuals {i+1}/{len(rows)}", flush=True)
    finally:
        np.save(cache, np.asarray(residuals))
        board.close()
    labels = np.asarray([r["choice"] for r in rows])
    train = np.asarray([r["split"] == "train" for r in rows])
    dev = np.asarray([r["split"] == "dev" for r in rows])
    test = np.asarray([r["split"] == "test" for r in rows])
    def predict(model, x, mask, guarded):
        predictions = []
        for row, score in zip(np.asarray(rows, dtype=object)[mask], model.decision_function(x[mask])):
            if guarded:
                score = np.where(allowed(model.classes_, row["history"], row["question"]), score, -np.inf)
            else:
                score = np.where([c not in {h["choice"] for h in row["history"]} for c in model.classes_], score, -np.inf)
            predictions.append(str(model.classes_[score.argmax()]))
        return np.asarray(predictions)
    best = None
    for scale in (4., 8., 12., 24.):
        x = np.stack([features(v, row["history"], scale) for v, row in zip(residuals, rows)])
        for c in (0.01, 0.1, 1., 10.):
            model = LogisticRegression(C=c, max_iter=1000, class_weight="balanced").fit(x[train], labels[train])
            accuracy = np.mean(predict(model,x,dev,True) == labels[dev])
            raw = np.mean(predict(model,x,dev,False) == labels[dev])
            if best is None or (accuracy,raw) > best[:2]:
                best = (accuracy,raw,scale,model,x)
    _, _, scale, model, x = best
    predictions = predict(model,x,test,True)
    accuracy = np.mean(predictions == labels[test])
    raw_accuracy = np.mean(predict(model,x,test,False)==labels[test])
    np.savez(a.out/"accelerator-policy.npz", weights=model.coef_.astype(np.float32),
        bias=model.intercept_.astype(np.float32), classes=model.classes_, scale=scale)
    report = {"source": "KV260 physical FPGA residuals", "train": int(train.sum()), "test": int(test.sum()), "raw_accuracy": float(raw_accuracy),
              "accuracy": float(accuracy), "predictions": [
                  {**r, "predicted": v} for r,v in zip(np.asarray(rows,dtype=object)[test],predictions)]}
    (a.out/"report.json").write_text(json.dumps(report, indent=2))
    print(json.dumps({k:v for k,v in report.items() if k != "predictions"}), flush=True)

if __name__ == "__main__":
    main()
