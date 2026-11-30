from __future__ import annotations

import torch  # Tensor type used by the PyTorch model forward pass.
from torch import nn


# One inference window contains approximately 2.05 seconds of one-axis acceleration values.
WINDOW_SIZE = 64
SAMPLE_RATE_HZ = 31.25
# Output-index order used by both the neural network and compact payload codec.
CLASS_NAMES = ("normal", "vibration_anomaly")


class TinyVibrationCNN(nn.Module):
    """A compact two-layer 1D CNN for one-axis vibration windows."""

    def __init__(self) -> None:
        super().__init__()
        # Feature extractor: two temporal convolutions, nonlinearities, pooling, then one value/channel.
        self.features = nn.Sequential(
            nn.Conv1d(1, 8, kernel_size=5, padding=2),
            nn.ReLU(),
            nn.MaxPool1d(2),
            nn.Conv1d(8, 16, kernel_size=3, padding=1),
            nn.ReLU(),
            nn.AdaptiveAvgPool1d(1),
        )
        # Final layer produces one logit for each class; softmax is applied by the caller.
        self.classifier = nn.Linear(16, len(CLASS_NAMES))

    def forward(self, values: torch.Tensor) -> torch.Tensor:
        """Map a [batch, 1, 64] vibration tensor to unnormalised class scores."""
        return self.classifier(self.features(values).squeeze(-1))


def parameter_count(model: nn.Module) -> int:
    """Return trainable plus non-trainable parameter tensor element count for display/tests."""
    return sum(parameter.numel() for parameter in model.parameters())
