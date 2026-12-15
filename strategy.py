import math
from statistics import fmean, pstdev


CANDLE_SECONDS = 900
LOOKBACK = 20
MIN_SAMPLES = 12
MIN_LABELS_PER_CLASS = 5
MIN_TRAINING_TRADES = 30


def features(candles):
    if len(candles) != LOOKBACK:
        return None
    if any(row["samples"] < MIN_SAMPLES for row in candles):
        return None
    if any(b["bucket"] - a["bucket"] != CANDLE_SECONDS for a, b in zip(candles, candles[1:])):
        return None
    closes = [float(row["close"]) for row in candles]
    returns = [b / a - 1 for a, b in zip(closes, closes[1:])]
    return {
        "trend": fmean(closes[-5:]) / fmean(closes) - 1,
        "momentum": closes[-1] / closes[-5] - 1,
        "volatility": pstdev(returns),
    }


def vector(signals):
    return [1.0] + [max(-5, min(5, signals[key] * 100)) for key in ("trend", "momentum", "volatility")]


def probability(history, current):
    """Fit a small regularized logistic model only on already closed trades."""
    wins = sum(label for _, label in history)
    if len(history) < MIN_TRAINING_TRADES or min(wins, len(history) - wins) < MIN_LABELS_PER_CLASS:
        return None

    def predict(weights, inputs):
        score = sum(w * x for w, x in zip(weights, inputs))
        return 1 / (1 + math.exp(-max(-40, min(40, score))))

    weights = [0.0] * 4
    examples = [(vector(signals), label) for signals, label in history]
    for _ in range(100):
        gradient = [0.0] * len(weights)
        for inputs, label in examples:
            error = predict(weights, inputs) - label
            for i, value in enumerate(inputs):
                gradient[i] += error * value
        for i in range(len(weights)):
            weights[i] -= 0.15 * (gradient[i] / len(examples) + (0.02 * weights[i] if i else 0))
    return predict(weights, vector(current))
