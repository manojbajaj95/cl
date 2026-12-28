"""Promotion/demotion state, correction memory and System 0 rule compilation."""
import ast
import collections
import math
import re

from sklearn.feature_extraction.text import TfidfVectorizer

SAFE_BUILTINS = {f.__name__: f for f in (
    any, all, len, sum, bool, str, int, float, min, max, abs, sorted, reversed, set, frozenset,
    dict, list, tuple, enumerate, range, zip, map, filter, isinstance)}
BANNED = (ast.Import, ast.ImportFrom, ast.While, ast.With, ast.Try, ast.Raise, ast.ClassDef,
          ast.Global, ast.Nonlocal, ast.AsyncFunctionDef, ast.Await, ast.Yield, ast.YieldFrom)


def compile_rule(code):
    """Compile generated `def match(title, brand, bullets)`; None if it is not safe to run."""
    try:
        tree = ast.parse(code.replace("import re\n", ""))
    except SyntaxError:
        return None
    for node in ast.walk(tree):
        name = getattr(node, "attr", None) or getattr(node, "id", None) or ""
        if isinstance(node, BANNED) or name.startswith("_") or name in ("format", "format_map"):
            return None
    scope = {"__builtins__": SAFE_BUILTINS, "re": re}
    try:
        exec(compile(tree, "<rule>", "exec"), scope)
    except Exception:
        return None
    match = scope.get("match")
    if not callable(match):
        return None

    def safe(item):
        try:
            return bool(match(item["title"], item["brand"], item["bullets"]))
        except Exception:
            return False
    return safe


def rule_quality(rule, label, history):
    """(precision, recall) of a rule on (item, label) history."""
    fired = [truth for item, truth in history if rule(item)]
    positives = sum(truth == label for _, truth in history)
    hits = sum(truth == label for truth in fired)
    return (hits / len(fired) if fired else 0.0, hits / positives if positives else 0.0)


def wilson_lower(successes, n, z=1.28):
    if not n:
        return 0.0
    p = successes / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (centre - margin) / (1 + z * z / n)


class Skills:
    """One skill per category. Level 2 = System 2, 1 = System 1, 0 = System 0."""

    def __init__(self, theta_promote=0.7, theta_s2=0.6, window=30, n_min=5, slack=0.3, limit=1.0):
        self.theta_promote, self.theta_s2 = theta_promote, theta_s2
        self.n_min, self.slack, self.limit = n_min, slack, limit
        self.level = collections.defaultdict(lambda: 2)
        self.agree = collections.defaultdict(lambda: collections.deque(maxlen=window))
        self.s2_score = collections.defaultdict(list)
        self.cusum = collections.defaultdict(float)

    def s2_ok(self, c):
        scores = self.s2_score[c][-30:]
        return len(scores) >= 2 and sum(scores) / len(scores) >= self.theta_s2

    def ready_for_s1(self, c):
        a = self.agree[c]
        return (self.level[c] == 2 and len(a) >= self.n_min
                and wilson_lower(sum(a), len(a)) >= self.theta_promote and self.s2_ok(c))

    def promote(self, c):
        self.level[c] -= 1
        self.cusum[c] = 0.0

    def observe_lower(self, c, failed):
        """CUSUM drift detector on a System 1/0 answer of c. True if the skill was demoted."""
        if self.level[c] == 2:
            return False
        self.cusum[c] = max(0.0, self.cusum[c] + float(failed) - self.slack)
        if self.cusum[c] <= self.limit:
            return False
        self.level[c] += 1
        self.cusum[c] = 0.0
        self.agree[c].clear()
        return True


class Memory:
    """Retrieved correction memory: title similarity over corrected items."""

    def __init__(self, k=3, floor=0.15):
        self.k, self.floor = k, floor
        self.rows = []
        self.index = None

    def add(self, title, label):
        self.rows.append((title, label))
        self.index = None

    def fit(self):
        if self.rows and self.index is None:
            vectorizer = TfidfVectorizer(sublinear_tf=True)
            self.index = vectorizer, vectorizer.fit_transform([t for t, _ in self.rows])

    def retrieve(self, title):
        if not self.rows:
            return []
        self.fit()
        vectorizer, matrix = self.index
        scores = (matrix @ vectorizer.transform([title]).T).toarray().ravel()
        best = sorted(range(len(scores)), key=lambda i: (-scores[i], i))[:self.k]
        return [{"title": self.rows[i][0], "correct_category": self.rows[i][1]}
                for i in best if scores[i] >= self.floor]
