"""三条件人类评分的标签层分析（不需要 GPU，不读取音视频）。

对每个数据集回答：
  A. 只听 / 只看 / 视听三条件的人类判断差多少，其中多少超出评分者抽样噪声。
  B. 视听判断能在多大程度上由两个单模态判断按固定规则合成。
  C. 每段约 10 票时，各个关系量本身有多可靠（分半信度）。
  D. 只听与只看冲突时，视听判断跟谁走。
  E. （两个数据集都给时）在 CREMA-D 上拟合的合成规则直接用到 RAVDESS 上。

输入：
  CREMA-D 官方仓库根目录：finishedResponses.csv、finishedEmoResponses.csv；
      tabulatedVotes.csv（根目录或 processedResults/ 下）若存在，用于逐格核对票数
  RAVDESS 论文补充材料 S5 Table（journal.pone.0196391.s008.xlsx），用其中的 Speech_EmoCategory 表
  EmotionTalk 标注根目录：其下有 Audio、Video、Multimodal（及 Text）四个标注包，
      每个话语一个 JSON（可在任意层子目录中），文件名为话语 ID

用法：
  python label_analysis.py --cremad /path/to/CREMA-D --ravdess /path/to/S5.xlsx \
      --emotiontalk /path/to/EmotionTalk标注根目录 --out results/

EmotionTalk 会多输出一份 emotiontalk_audit.json：核对 emotion_result 的来源、
各标注包之间的一致程度、标注键 A–E 是否对应固定的人。
--emotiontalk-keys BCDE 可只用部分标注键重算，用于敏感性比较。

新增数据集只需写一个返回 Dataset 的读取函数。
"""

import argparse
import json
import os
from collections import Counter, defaultdict
from dataclasses import dataclass

import numpy as np
import pandas as pd
from scipy.optimize import minimize
from scipy.stats import spearmanr

EPS = 1e-6
CONDS = ["A", "V", "AV"]
PAIRS = [("A", "A"), ("V", "V"), ("AV", "AV"), ("A", "V"), ("A", "AV"), ("V", "AV")]


@dataclass
class Dataset:
    name: str
    classes: list      # 类别名
    neutral: list      # 视为"中性"的类别下标
    clips: np.ndarray  # 片段 ID
    groups: np.ndarray  # 划分用的分组（演员）
    votes: dict        # 条件 -> [n_clips, max_raters] 的类别下标，缺失为 -1


# ---------- 读取 ----------

def load_cremad(root):
    emos = ["A", "D", "F", "H", "N", "S"]
    r = pd.read_csv(os.path.join(root, "finishedResponses.csv"), index_col=0, low_memory=False)
    # 与官方 processFinishedResponses.R 一致：去掉首次点击超过 10 秒的回答
    e = pd.read_csv(os.path.join(root, "finishedEmoResponses.csv"), index_col=0, low_memory=False)
    key = lambda d: d.sessionNums * 1000 + d.queryType * 100 + d.questNum
    slow = set(key(e[pd.to_numeric(e.ttr, errors="coerce") > 10000]))
    r = r[~key(r).isin(slow) & r.respEmo.isin(emos)]
    clips = np.sort(r.clipName.unique())
    idx = {c: i for i, c in enumerate(clips)}
    votes = {}
    for q, c in zip([1, 2, 3], CONDS):
        sub = r[r.queryType == q]
        ci = sub.clipName.map(idx).to_numpy()
        ei = sub.respEmo.map({x: i for i, x in enumerate(emos)}).to_numpy()
        pos = sub.groupby("clipName").cumcount().to_numpy()
        m = -np.ones((len(clips), pos.max() + 1), dtype=int)
        m[ci, pos] = ei
        votes[c] = m
    ds = Dataset("CREMA-D", emos, [emos.index("N")], clips,
                 np.array([c.split("_")[0] for c in clips]), votes)
    tabs = [os.path.join(root, "processedResults", "tabulatedVotes.csv"),
            os.path.join(root, "tabulatedVotes.csv")]
    tab = next((t for t in tabs if os.path.exists(t)), None)
    if tab:  # 与官方票数表逐格核对
        t = pd.read_csv(tab, index_col=0)
        for q, c in zip([1, 2, 3], CONDS):
            ref = t[t.index // 100000 == q].set_index("fileName").loc[clips, emos].to_numpy()
            assert (ref == counts(ds, c)).all(), f"与 tabulatedVotes 不一致：{c}"
    return ds


def load_ravdess(xlsx):
    classes = ["neutral", "calm", "happy", "sad", "angry", "fearful", "disgust", "surprise", "none"]
    d = pd.read_excel(xlsx, sheet_name="Speech_EmoCategory", header=2)
    rcols = [f"R{i}" for i in range(1, 11)]
    d["clip"] = d.Filename.str.slice(3, 20)  # 去掉呈现方式前缀
    votes = {}
    for mod, c in zip(["AO", "VO", "AV"], CONDS):
        sub = d[d.Modality == mod].set_index("clip").sort_index()
        votes[c] = sub[rcols].to_numpy(dtype=int) - 1
        clips = sub.index.to_numpy()
        actors = sub.ActorID.to_numpy()
    return Dataset("RAVDESS-Speech", classes, [0, 1], clips, actors, votes)


ET_DIRS = {"T": "Text", "A": "Audio", "V": "Video", "AV": "Multimodal"}


def read_emotiontalk(root):
    """返回 {条件: {话语 ID: JSON 内容}}。"""
    sub = {d.lower(): d for d in os.listdir(root) if os.path.isdir(os.path.join(root, d))}
    raw = {}
    for c, name in ET_DIRS.items():
        if name.lower() not in sub:
            continue
        recs = {}
        for dp, _, fs in os.walk(os.path.join(root, sub[name.lower()])):
            for fn in fs:
                if fn.endswith((".json", ".jsonl")):
                    with open(os.path.join(dp, fn), encoding="utf-8") as f:
                        recs[os.path.splitext(fn)[0]] = json.loads(f.read())
        raw[c] = recs
    return raw


def load_emotiontalk(raw, keys="ABCDE"):
    ids = sorted(set.intersection(*[set(raw[c]) for c in CONDS]))
    classes = sorted({raw[c][i]["data"][k]["emotion"]
                      for c in CONDS for i in ids for k in keys if k in raw[c][i]["data"]})
    ci = {e: j for j, e in enumerate(classes)}
    votes = {c: np.array([[ci[raw[c][i]["data"][k]["emotion"]] if k in raw[c][i]["data"] else -1
                           for k in keys] for i in ids]) for c in CONDS}
    name = "EmotionTalk" if keys == "ABCDE" else f"EmotionTalk（标注键 {keys}）"
    return Dataset(name, classes, [ci["neutral"]], np.array(ids),
                   np.array([str(raw["AV"][i].get("speaker_id")) for i in ids]), votes)


def audit_emotiontalk(raw):
    """发布标注的结构核查：不做任何统计推断，只数一致的条数。"""
    conds = [c for c in ET_DIRS if c in raw]
    ids = sorted(set.intersection(*[set(raw[c]) for c in conds]))
    n = len(ids)
    out = {"各标注包的话语数": {ET_DIRS[c]: len(raw[c]) for c in conds}, "共同话语数": n}

    def argmax_set(d):
        m = max(d.values())
        return {k for k, v in d.items() if v == m}

    lab = {c: {i: {k: v["emotion"] for k, v in raw[c][i]["data"].items()} for i in ids}
           for c in conds}
    within = {}
    for c in conds:
        st = Counter()
        for i in ids:
            r = raw[c][i]
            res, d = r.get("emotion_result"), r["data"]
            ks = sorted(d)
            cnt = Counter(d[k]["emotion"] for k in ks)
            conf_sum = defaultdict(float)
            for k in ks:
                conf_sum[d[k]["emotion"]] += float(d[k].get("Confidence_degree", 0) or 0)
            conf_mean = {e: conf_sum[e] / cnt[e] for e in cnt}
            rest = Counter(d[k]["emotion"] for k in ks[1:])
            tops = argmax_set(cnt)
            st["等于第一个标注键（A）的类别"] += res == d[ks[0]]["emotion"]
            st["属于五票中票数最多的类别"] += res in tops
            st["五票有唯一最高票"] += len(tops) == 1
            st["等于置信度求和最大的类别"] += res in argmax_set(conf_sum)
            st["等于平均置信度最大的类别（论文公式）"] += res in argmax_set(conf_mean)
            st["键 A 的类别属于其余各票中票数最多的类别"] += d[ks[0]]["emotion"] in argmax_set(rest)
        within[ET_DIRS[c]] = {k: v / n for k, v in st.items()}
    out["各标注包内 emotion_result 的来源（占共同话语的比例）"] = within

    between = {}
    for x, y in [("A", "AV"), ("V", "AV"), ("T", "AV"), ("A", "V")]:
        if x not in raw or y not in raw:
            continue
        st, same_key, cross_key = Counter(), Counter(), Counter()
        for i in ids:
            a, b = lab[x][i], lab[y][i]
            st["emotion_result 相同"] += raw[x][i].get("emotion_result") == raw[y][i].get("emotion_result")
            st["五票的类别计数完全相同"] += Counter(a.values()) == Counter(b.values())
            for k in a:
                for k2 in b:
                    tgt = same_key if k == k2 else cross_key
                    tgt[k if k == k2 else "all"] += a[k] == b[k2]
                    tgt[("n", k) if k == k2 else ("n", "all")] += 1
        res = {k: v / n for k, v in st.items()}
        res["同一标注键在两个包中类别相同的比例"] = {
            k: same_key[k] / same_key[("n", k)] for k in sorted(k for k in same_key if isinstance(k, str))}
        res["不同标注键在两个包中类别相同的比例"] = cross_key["all"] / max(cross_key[("n", "all")], 1)
        between[f"{ET_DIRS[x]} 对 {ET_DIRS[y]}"] = res
    out["标注包之间"] = between
    return out


# ---------- 基本量 ----------

def counts(ds, c, mask=None):
    v = ds.votes[c]
    ok = v >= 0 if mask is None else (v >= 0) & mask
    K = len(ds.classes)
    m = np.zeros((v.shape[0], K))
    rows = np.repeat(np.arange(v.shape[0])[:, None], v.shape[1], 1)
    np.add.at(m, (rows[ok], v[ok]), 1)
    return m


def norm(c):
    return c / np.maximum(c.sum(-1, keepdims=True), 1)


def entropy(p):
    q = np.clip(p, EPS, 1.0)
    return -(p * np.log(q)).sum(-1) / np.log(p.shape[-1])


def kl(p, q):
    return (p * (np.log(np.clip(p, EPS, 1)) - np.log(np.clip(q, EPS, 1)))).sum(-1)


def js(p, q):
    m = 0.5 * (p + q)
    return (0.5 * kl(p, m) + 0.5 * kl(q, m)) / np.log(2)


def unique_top(c):
    s = np.sort(c, -1)
    return np.where(s[:, -1] > s[:, -2], c.argmax(-1), -1)


def smooth(p, a=0.02):
    return (1 - a) * p + a / p.shape[-1]


def softmax(z):
    z = z - z.max(1, keepdims=True)
    e = np.exp(z)
    return e / e.sum(1, keepdims=True)


def folds_by_group(groups, n_folds=5, seed=0):
    uniq = np.unique(groups)
    np.random.default_rng(seed).shuffle(uniq)
    f = {g: i % n_folds for i, g in enumerate(uniq)}
    return np.array([f[g] for g in groups])


# ---------- B. 由单模态分布合成视听分布 ----------

def fit_loglinear(la, lv, C, feats=None, bias=True):
    """log p_AV = alpha * log q_A + beta * log q_V (+ b_k)；
    feats 给定时 alpha、beta 是样本特征的线性函数。"""
    n, K = la.shape
    F = np.ones((n, 1)) if feats is None else np.hstack([np.ones((n, 1)), feats])
    d = F.shape[1]

    def unpack(t):
        return t[:d], t[d:2 * d], (t[2 * d:] if bias else np.zeros(K))

    def f(t):
        wa, wv, b = unpack(t)
        logp = np.log(softmax((F @ wa)[:, None] * la + (F @ wv)[:, None] * lv + b))
        return -(C * logp).sum() / C.sum()

    x0 = np.zeros(2 * d + (K if bias else 0))
    x0[0] = x0[d] = 1.0
    wa, wv, b = unpack(minimize(f, x0, method="L-BFGS-B").x)

    def predict(la_n, lv_n, feats_n=None):
        Fn = np.ones((len(la_n), 1)) if feats_n is None else np.hstack(
            [np.ones((len(la_n), 1)), feats_n])
        return softmax((Fn @ wa)[:, None] * la_n + (Fn @ wv)[:, None] * lv_n + b)

    return predict, {"alpha": wa.tolist(), "beta": wv.tolist()}


def fit_matrix(la, lv, C, l2=1e-3):
    """log p_AV = W_A log q_A + W_V log q_V + b，W 为 K×K 矩阵（含跨类别项）。"""
    X = np.hstack([la, lv])
    d, K = X.shape[1], la.shape[1]
    N = C.sum()

    def f(t):
        W, b = t[:d * K].reshape(d, K), t[d * K:]
        p = softmax(X @ W + b)
        g = (p * C.sum(1, keepdims=True) - C) / N
        return (-(C * np.log(p)).sum() / N + l2 * (W ** 2).sum(),
                np.concatenate([(X.T @ g + 2 * l2 * W).ravel(), g.sum(0)]))

    t = minimize(f, np.zeros(d * K + K), jac=True, method="L-BFGS-B").x
    W, b = t[:d * K].reshape(d, K), t[d * K:]
    return lambda a, v: softmax(np.hstack([a, v]) @ W + b)


def score(q, C, p):
    top = unique_top(C)
    ok = top >= 0
    return {"JS": float(js(q, p).mean()), "KL": float(kl(q, p).mean()),
            "top1": float((p.argmax(1)[ok] == top[ok]).mean())}


def noise_floor(q, n_votes, n_rep=200, seed=0):
    """若预测恰等于真实分布，仅因每段票数有限而剩下的期望 JS（用观测分布代入估计）。"""
    rng = np.random.default_rng(seed)
    p = smooth(q)
    tot = np.zeros(len(p))
    for _ in range(n_rep):
        c = np.stack([rng.multinomial(int(n), pi) for n, pi in zip(n_votes, p)])
        tot += js(norm(c), p)
    return float((tot / n_rep).mean())


def fusion_rules(C, folds, subsets):
    qa, qv, qav = norm(C["A"]), norm(C["V"]), norm(C["AV"])
    la, lv = np.log(smooth(qa)), np.log(smooth(qv))
    feats = np.stack([entropy(qa), entropy(qv)], 1)
    n, K = qa.shape
    preds = {
        "只用只听分布": smooth(qa),
        "只用只看分布": smooth(qv),
        "算术平均": smooth(0.5 * (qa + qv)),
        "乘积": softmax(la + lv),
    }
    names = ["线性加权，全局权重", "对数线性，全局权重", "对数线性，全局权重+类别偏置",
             "对数线性，权重随两个单模态熵变化", "对数线性，K×K 权重矩阵"]
    cv = {k: np.zeros((n, K)) for k in names}
    w_v = []
    ws = np.linspace(0, 1, 101)
    for fo in np.unique(folds):
        tr, te = folds != fo, folds == fo
        nll = [-(C["AV"][tr] * np.log(smooth(w * qv[tr] + (1 - w) * qa[tr]))).sum() for w in ws]
        w = ws[int(np.argmin(nll))]
        w_v.append(float(w))
        cv[names[0]][te] = smooth(w * qv[te] + (1 - w) * qa[te])
        cv[names[1]][te] = fit_loglinear(la[tr], lv[tr], C["AV"][tr], bias=False)[0](la[te], lv[te])
        cv[names[2]][te] = fit_loglinear(la[tr], lv[tr], C["AV"][tr])[0](la[te], lv[te])
        cv[names[3]][te] = fit_loglinear(la[tr], lv[tr], C["AV"][tr], feats[tr])[0](
            la[te], lv[te], feats[te])
        cv[names[4]][te] = fit_matrix(la[tr], lv[tr], C["AV"][tr])(la[te], lv[te])
    preds.update(cv)
    # 每个样本一个自由参数：是上界，不是可达到的结果
    w51 = np.linspace(0, 1, 51)
    cand = np.stack([smooth(w * qv + (1 - w) * qa) for w in w51])
    best = np.stack([kl(qav, c) for c in cand]).argmin(0)
    preds["线性加权，逐样本最优权重（上界）"] = cand[best, np.arange(n)]

    out = {}
    for sname, m in subsets.items():
        out[sname] = {k: score(qav[m], C["AV"][m], p[m]) for k, p in preds.items()}
        out[sname]["噪声下限"] = {"JS": noise_floor(qav[m], C["AV"][m].sum(1))}
        out[sname]["片段数"] = int(m.sum())
    return out, {"线性加权的只看权重（各折）": w_v,
                 "逐样本最优只看权重": {"均值": float(w51[best].mean()),
                                 "为0的比例": float((best == 0).mean()),
                                 "为1的比例": float((best == 50).mean())}}


# ---------- C. 分半 ----------

def split_half(ds, n_rep=20, seed=0):
    rng = np.random.default_rng(seed)
    keys = ["H_A", "H_V", "H_AV", "JS(A,V)", "JS(A,AV)", "JS(V,AV)", "主导度", "H_AV-min(H_A,H_V)"]
    rho = {k: [] for k in keys}
    pj, pt, kappa = {p: [] for p in PAIRS}, {p: [] for p in PAIRS}, []
    for _ in range(n_rep):
        # 每个（片段, 条件）内把评分者随机分成不相交的两半
        half = [{}, {}]
        for c in CONDS:
            v = ds.votes[c]
            order = np.argsort(np.where(v >= 0, rng.random(v.shape), 2), 1)
            rank = np.argsort(order, 1)
            nv = (v >= 0).sum(1, keepdims=True)
            half[0][c] = counts(ds, c, rank < nv / 2)
            half[1][c] = counts(ds, c, (rank >= nv / 2) & (rank < nv))
            assert (half[0][c] + half[1][c] == counts(ds, c)).all()
        vals = []
        for cnt in half:
            qa, qv, qav = norm(cnt["A"]), norm(cnt["V"]), norm(cnt["AV"])
            ha, hv, hav = entropy(qa), entropy(qv), entropy(qav)
            ta, tv = unique_top(cnt["A"]), unique_top(cnt["V"])
            vals.append({"H_A": ha, "H_V": hv, "H_AV": hav, "JS(A,V)": js(qa, qv),
                         "JS(A,AV)": js(qa, qav), "JS(V,AV)": js(qv, qav),
                         "主导度": js(qav, qa) - js(qav, qv),
                         "H_AV-min(H_A,H_V)": hav - np.minimum(ha, hv),
                         "conf": np.where((ta < 0) | (tv < 0), -1, (ta != tv).astype(int))})
        for k in keys:
            rho[k].append(spearmanr(vals[0][k], vals[1][k]).statistic)
        for x, y in PAIRS:
            t0, t1 = unique_top(half[0][x]), unique_top(half[1][y])
            ok = (t0 >= 0) & (t1 >= 0)
            pj[(x, y)].append(js(norm(half[0][x]), norm(half[1][y])).mean())
            pt[(x, y)].append((t0[ok] != t1[ok]).mean())
        a, b = vals[0]["conf"], vals[1]["conf"]
        ok = (a >= 0) & (b >= 0)
        a, b = a[ok], b[ok]
        po = (a == b).mean()
        pe = a.mean() * b.mean() + (1 - a.mean()) * (1 - b.mean())
        kappa.append((po - pe) / (1 - pe))
    out = {"关系量的分半 Spearman（半数评分者）及 Spearman-Brown 校正到全部评分者": {}}
    for k in keys:
        r = float(np.mean(rho[k]))
        out[next(iter(out))][k] = {"半数": r, "校正": 2 * r / (1 + r)}
    out["冲突标签在两半之间的 kappa"] = float(np.mean(kappa))
    out["半数评分者对半数评分者"] = {
        f"{x}-{y}": {"JS": float(np.mean(pj[(x, y)])), "最高票不同的比例": float(np.mean(pt[(x, y)]))}
        for x, y in PAIRS}
    return out


# ---------- 汇总 ----------

def analyse(ds):
    C = {c: counts(ds, c) for c in CONDS}
    qa, qv, qav = norm(C["A"]), norm(C["V"]), norm(C["AV"])
    ha, hv, hav = entropy(qa), entropy(qv), entropy(qav)
    ta, tv, tav = unique_top(C["A"]), unique_top(C["V"]), unique_top(C["AV"])
    neu = np.array(ds.neutral)
    a_neu, v_neu = np.isin(ta, neu), np.isin(tv, neu)
    both = (ta >= 0) & (tv >= 0)
    # RAVDESS 的中性与平静视为同一类来判断冲突
    same = (ta == tv) | (a_neu & v_neu)
    conflict = both & ~same
    res = {"数据集": ds.name, "片段数": int(len(ds.clips)), "类别": ds.classes}
    res["A_条件间差异"] = {
        "每段票数均值": {c: float(C[c].sum(1).mean()) for c in CONDS},
        "归一化熵均值": {"A": float(ha.mean()), "V": float(hv.mean()), "AV": float(hav.mean())},
        "只听与只看均有唯一最高票的片段数": int(both.sum()),
        "其中最高票不同的片段数": int(conflict.sum()),
        "比例": float(conflict.sum() / both.sum()),
        "冲突类型": {
            "只听中性、只看非中性": int((conflict & a_neu).sum()),
            "只看中性、只听非中性": int((conflict & v_neu).sum()),
            "两者都非中性且不同": int((conflict & ~a_neu & ~v_neu).sum())},
        "JS均值": {"A-V": float(js(qa, qv).mean()), "A-AV": float(js(qa, qav).mean()),
                 "V-AV": float(js(qv, qav).mean())},
        "视听分布更接近只看的片段比例": float((js(qav, qv) < js(qav, qa)).mean()),
        "视听熵高于较低单模态熵的片段数": int((hav > np.minimum(ha, hv) + 1e-12).sum()),
    }

    def follow(m):
        m = m & (tav >= 0)
        return {"片段数": int(m.sum()), "同只看": float((tav[m] == tv[m]).mean()),
                "同只听": float((tav[m] == ta[m]).mean()),
                "两者都不同": float(((tav[m] != tv[m]) & (tav[m] != ta[m])).mean())}

    res["D_冲突片段的视听最高票"] = {
        "全部冲突片段": follow(conflict),
        "两者都非中性的冲突片段": follow(conflict & ~a_neu & ~v_neu),
        "按只听最高票": {ds.classes[i]: {
            "片段数": int((conflict & (tav >= 0) & (ta == i)).sum()),
            "视听同只听": float((tav == ta)[conflict & (tav >= 0) & (ta == i)].mean())}
            for i in range(len(ds.classes)) if (conflict & (tav >= 0) & (ta == i)).sum() >= 20},
    }
    subsets = {"全部": np.ones(len(ds.clips), bool), "冲突片段": conflict,
               "两者都非中性的冲突片段": conflict & ~a_neu & ~v_neu, "非冲突片段": both & ~conflict}
    res["B_由单模态分布合成视听分布"], res["B_权重"] = fusion_rules(
        C, folds_by_group(ds.groups), subsets)
    res["C_分半"] = split_half(ds)
    return res


def transfer(src, dst, shared):
    """E. 在 src 上拟合合成规则，直接用到 dst 的共同类别上。
    只保留共同类别的票并重新归一化；三个条件各剩不足 5 票的片段不参与。"""
    def sub(ds):
        idx = [ds.classes.index(n) for n in shared[ds.name]]
        C = {c: counts(ds, c)[:, idx] for c in CONDS}
        keep = np.all([C[c].sum(1) >= 5 for c in CONDS], 0)
        return {c: C[c][keep] for c in CONDS}, ds.groups[keep]

    (Cs, _), (Cd, gd) = sub(src), sub(dst)
    lg = lambda C, c: np.log(smooth(norm(C[c])))
    qav = norm(Cd["AV"])
    preds = {
        "只用只看分布": smooth(norm(Cd["V"])),
        "算术平均": smooth(0.5 * (norm(Cd["A"]) + norm(Cd["V"]))),
        f"K×K 权重矩阵，在 {src.name} 上拟合": fit_matrix(lg(Cs, "A"), lg(Cs, "V"), Cs["AV"])(
            lg(Cd, "A"), lg(Cd, "V")),
    }
    f = folds_by_group(gd)
    own = np.zeros_like(qav)
    for fo in np.unique(f):
        tr, te = f != fo, f == fo
        own[te] = fit_matrix(lg(Cd, "A")[tr], lg(Cd, "V")[tr], Cd["AV"][tr])(
            lg(Cd, "A")[te], lg(Cd, "V")[te])
    preds[f"K×K 权重矩阵，在 {dst.name} 上拟合（按演员分组交叉验证）"] = own
    out = {k: score(qav, Cd["AV"], p) for k, p in preds.items()}
    out["噪声下限"] = {"JS": noise_floor(qav, Cd["AV"].sum(1))}
    out["片段数"] = int(len(qav))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cremad")
    ap.add_argument("--ravdess")
    ap.add_argument("--emotiontalk")
    ap.add_argument("--emotiontalk-keys", default="ABCDE")
    ap.add_argument("--out", default="results")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    dss = {}
    if args.cremad:
        dss["cremad"] = load_cremad(args.cremad)
    if args.ravdess:
        dss["ravdess"] = load_ravdess(args.ravdess)
    if args.emotiontalk:
        raw = read_emotiontalk(args.emotiontalk)
        with open(os.path.join(args.out, "emotiontalk_audit.json"), "w", encoding="utf-8") as f:
            json.dump(audit_emotiontalk(raw), f, ensure_ascii=False, indent=2)
        print("[EmotionTalk] 结构核查完成")
        keys = args.emotiontalk_keys
        dss["emotiontalk" if keys == "ABCDE" else f"emotiontalk_{keys}"] = load_emotiontalk(raw, keys)
    for k, ds in dss.items():
        res = analyse(ds)
        with open(os.path.join(args.out, f"label_analysis_{k}.json"), "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=2)
        print(f"[{ds.name}] 完成")
    if "cremad" in dss and "ravdess" in dss:
        shared = {"CREMA-D": ["A", "D", "F", "H", "N", "S"],
                  "RAVDESS-Speech": ["angry", "disgust", "fearful", "happy", "neutral", "sad"]}
        res = transfer(dss["cremad"], dss["ravdess"], shared)
        with open(os.path.join(args.out, "label_analysis_transfer.json"), "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=2)
        print("[CREMA-D → RAVDESS] 完成")


if __name__ == "__main__":
    main()
