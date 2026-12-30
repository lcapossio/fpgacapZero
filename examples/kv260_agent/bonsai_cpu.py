# SPDX-License-Identifier: Apache-2.0
"""INT8 CPU projections for Tagent's exact Bonsai integer model."""

import torch
from bonsai.tgolden import TBonsai, bitlen, rne_shift, sat


class CpuBonsai(TBonsai):
    """Keep ternary projections in signed bytes and use INT32 dot products."""

    def __init__(self, meta, arrays):
        super().__init__(meta, {key: value for key, value in arrays.items() if not key.endswith(".trits")})
        self.projections = {}
        for key, value in arrays.items():
            if key.endswith(".trits"):
                weight = torch.from_numpy(value).to(torch.int8).contiguous()
                packed = torch.ops.onednn.qlinear_prepack(weight, None)
                scales = torch.ones(weight.shape[0], dtype=torch.float32)
                zeros = torch.zeros(weight.shape[0], dtype=torch.int32)
                self.projections[key.removesuffix(".trits")] = (packed, scales, zeros)

    def lin(self, act, layer, matrix):
        key = f"L{layer}.{matrix}"
        shape = act.codes.shape
        codes = act.codes.reshape(-1, shape[-1]).to(torch.uint8).bitwise_xor(128).contiguous()
        packed, scales, zeros = self.projections[key]
        # Unit scales preserve the integer dot, which fits exactly in float32 for these dimensions.
        dots = torch.ops.onednn.qlinear_pointwise(codes, 1.0, 128, packed, scales, zeros,
                                                 None, 1.0, 0, torch.float32, "none", [], "")
        acc = dots.reshape(*shape[:-1], -1).long()

        # Match Tagent's row scale, rounding, and saturation after the integer dot.
        product = act.ma[..., None] * self.t[key + ".rm"]
        shift = bitlen(product) - 16
        multiplier = torch.where(product == 0, 0, product >> shift.clamp(min=0))
        exponent = torch.where(product == 0, 0, act.sa[..., None] + self.t[key + ".rs"] - shift)
        return sat(rne_shift(acc * multiplier, exponent), 24)
