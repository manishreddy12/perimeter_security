# Vibration Model

Edge-2 uses a 482-parameter 1D CNN over 64 synthetic samples. It predicts `normal` or `vibration_anomaly`; the checkpoint was trained on generated waveforms and has no field-accuracy claim.

One automatic example is sent per Webots run. Further vibration results are sent when `V` is pressed or a paired-scenario command requests a window.
