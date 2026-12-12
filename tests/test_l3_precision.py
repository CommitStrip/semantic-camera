"""Backend-level explicit mixed-vision boundaries; no weights."""
import pytest


def test_mixed_mode_requires_explicit_bf16_language():
    from scam.models import LocalTransformers
    from scam.l3_backend import LocalTransformersL3Backend
    for factory in (LocalTransformers, LocalTransformersL3Backend):
        with pytest.raises(ValueError):
            factory(model_path='unused', precision_mode='mixed_vision_fp32')


def test_real_module_precision_bridge_preserves_language_and_feature_order():
    import torch
    from scam.models import LocalTransformers

    class Tiny(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.vision_model = torch.nn.Linear(2, 2).bfloat16()
            self.mlp1 = torch.nn.Linear(2, 2).bfloat16()
            self.language_model = torch.nn.Linear(2, 2).bfloat16()
            self.seen = []

        def extract_feature(self, pixels):
            self.seen.append((pixels.clone(), pixels.dtype))
            return self.mlp1(self.vision_model(pixels))

    model = Tiny()
    original_language = model.language_model.weight.detach().clone()
    pixels = torch.tensor([[1, 2], [3, 4], [5, 6]], dtype=torch.bfloat16)
    provider = LocalTransformers(dtype='bfloat16', precision_mode='mixed_vision_fp32')
    provider._configure_precision(model)
    out = model.extract_feature(pixels)
    assert model.seen[0][1] == torch.float32
    assert torch.equal(model.seen[0][0], pixels.float())
    assert out.shape == (3, 2) and out.dtype == torch.bfloat16
    assert next(model.vision_model.parameters()).dtype == torch.float32
    assert next(model.mlp1.parameters()).dtype == torch.float32
    assert torch.equal(original_language, model.language_model.weight)
    assert pixels.dtype == torch.bfloat16
    with pytest.raises(ValueError, match='already configured'):
        provider._configure_precision(model)


def test_mixed_mode_refuses_missing_components_without_partial_conversion():
    import torch
    from scam.models import LocalTransformers
    model = torch.nn.Module()
    model.vision_model = torch.nn.Linear(2, 2).bfloat16()
    provider = LocalTransformers(dtype='bfloat16', precision_mode='mixed_vision_fp32')
    with pytest.raises(ValueError, match='requires'):
        provider._configure_precision(model)
    assert next(model.vision_model.parameters()).dtype == torch.bfloat16


def test_injected_provider_cannot_claim_unconfigured_mixed_mode():
    from scam.l3_backend import LocalTransformersL3Backend
    class Provider:
        dtype = 'bfloat16'
    with pytest.raises(ValueError, match='precision_mode mismatch'):
        LocalTransformersL3Backend(provider=Provider(), dtype='bfloat16',
                                  precision_mode='mixed_vision_fp32')


def test_uniform_mode_never_casts_or_wraps_existing_model():
    import torch
    from scam.models import LocalTransformers
    model = torch.nn.Linear(2, 2).bfloat16()
    provider = LocalTransformers(dtype='bfloat16')
    before = model.weight.detach().clone()
    provider._configure_precision(model)
    assert torch.equal(model.weight, before)
    assert not hasattr(model, '_scam_mixed_vision_configured')


def test_language_dtype_mismatch_refuses_before_visual_conversion():
    import torch
    from scam.models import LocalTransformers
    class Model(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.vision_model = torch.nn.Linear(2, 2).bfloat16()
            self.mlp1 = torch.nn.Linear(2, 2).bfloat16()
            self.language_model = torch.nn.Linear(2, 2).float()
        def extract_feature(self, x):
            return x
    model = Model()
    provider = LocalTransformers(dtype='bfloat16', precision_mode='mixed_vision_fp32')
    with pytest.raises(ValueError, match='BF16 language'):
        provider._configure_precision(model)
    assert next(model.vision_model.parameters()).dtype == torch.bfloat16
