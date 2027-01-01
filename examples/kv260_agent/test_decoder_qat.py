# SPDX-License-Identifier: Apache-2.0
import numpy as np
import torch

from train_decoder_qat import TernaryLoRA, a8, q11


def test_zero_adapter_matches_frozen_ternary_weights():
    rng = np.random.default_rng(7)
    trits = rng.integers(-1, 2, size=(16, 2, 64), dtype=np.int8)
    scales = np.full((16, 2), 0.03125, np.float16)
    scales[0, 0] = 0
    adapter = TernaryLoRA(trits, scales, rank=4)
    weight, projected = adapter.weights()
    np.testing.assert_array_equal(projected.detach().numpy(), trits)
    torch.testing.assert_close(weight, adapter.base, rtol=0, atol=0)
    x = torch.randn(3, 128)
    torch.testing.assert_close(adapter(x, True), adapter(x, False), rtol=0, atol=0)


def test_quantized_merge_has_gradient_and_fixed_group_scales():
    trits = np.zeros((8, 2, 64), dtype=np.int8)
    scales = np.full((8, 2), 0.03125, np.float16)
    adapter = TernaryLoRA(trits, scales, rank=2)
    with torch.no_grad():
        adapter.a.fill_(0.2)
        adapter.b.fill_(0.2)
    weight, codes = adapter.weights()
    assert torch.all(codes == 1)
    torch.testing.assert_close(weight, torch.full_like(weight, .03125), rtol=0, atol=0)
    weight.sum().backward()
    assert torch.count_nonzero(adapter.a.grad) and torch.count_nonzero(adapter.b.grad)


def test_activation_quantization_preserves_gradient():
    x = torch.tensor([[0.25, 0.5, 0.75, 1.0]], requires_grad=True)
    y = q11(a8(x))
    assert torch.all(y * 2048 == (y * 2048).round())
    y.sum().backward()
    torch.testing.assert_close(x.grad, torch.ones_like(x))
