"""Verify recorded actions and compare the two fits on the same market dates."""
from hashlib import sha256
import json
import numpy as np
from experiment import EXP, OUT, ROOT, SCRATCH, FEATURES, load_policy, read, save


def load_object(ref):
    f = ROOT / "research/S019/assets/evidence" / EXP.name / (ref["sha256"] + ".json")
    raw = f.read_bytes()
    assert sha256(raw).hexdigest() == ref["sha256"]
    return json.loads(raw)


def audit():
    accounts = read(OUT / "accounts.json")
    rows = {}
    for cid, result in accounts.items():
        header = load_object(result["account"])
        ledger = load_object(header["candidate_ref"])["run"]
        benchmark = load_object(header["benchmark_ref"])["run"]
        counts = np.asarray(ledger["metrics"]["rolling_60_closed_cycle_counts"])
        assert len(counts) == result["windows"]
        assert np.mean(counts >= 3) == result["coverage"] and np.median(counts) == result["frequency"]
        assert abs(result["annual"] - ledger["metrics"]["annualized_return"]) < 1e-12
        assert abs(result["benchmark_drawdown"] - benchmark["metrics"]["daily_max_drawdown"]) < 1e-12
        model = load_policy(SCRATCH / cid)
        for decision in ledger["decisions"]:
            calc = decision["explanation"]["calculation"]
            inputs = calc["inputs"]
            gross = model.utilities([inputs[k] for k in FEATURES[:11]], model.TREES)
            net = gross - .001 * np.abs(np.asarray(model.ACTIONS) - inputs["confirmed_stock_weight"])
            np.testing.assert_allclose(net, [inputs[f"net_utility_{i*25}"] for i in range(5)], atol=1e-9, rtol=0.)
            assert model.ACTIONS[int(np.argmax(net))] == decision["target"]
        daily = ledger["account_daily"]
        earlier = [r for r in daily if r["session"] < "2025-01-02"]
        start_equity = earlier[-1]["equity"] if earlier else 100000.
        decisions = [r for r in ledger["decisions"] if r["execution_start"][:10] >= "2025-01-02"]
        assert len(decisions) == 5949
        rows[cid] = dict(checked_actions=len(ledger["decisions"]), since_2025_return=daily[-1]["equity"]/start_equity-1,
                         since_2025_mean_target=float(np.mean([r["target"] for r in decisions])),
                         since_2025_zero_targets=sum(r["target"] == 0 for r in decisions), since_2025_decisions=len(decisions))
    save(OUT / "audit.json", rows)


if __name__ == "__main__":
    audit()

