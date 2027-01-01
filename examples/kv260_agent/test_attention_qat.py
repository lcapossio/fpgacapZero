# SPDX-License-Identifier: Apache-2.0
import numpy as np
import torch

from train_attention_qat import FrozenDown, first_difference, matched_contrasts


def test_contrast_is_at_first_shared_prefix_divergence():
    assert first_difference([576,13964,3],[576,4646,3])==(1,13964,4646)
    assert first_difference([50952,3],[8748,3])==(0,50952,8748)


def test_matched_groups_contrast_only_selected_causes_and_count():
    def row(fixture,target,extra=False):
        return dict(kind="diagnosis",group="train-00",fixture=fixture,question="Same question?",target=target,extra_count=extra)
    rows=[row("healthy",[576,4269]),row("paused",[576,13964]),row("stopped",[576,4646]),
          row("both",[11733,2]),row("backpressure",[50952,2,9]),row("paced",[8748,2,9]),
          row("paced",[8748,2,8],True)]
    expected=[("positive",4,5,0,50952,8748),("zero",1,2,1,13964,4646),
              ("zero",1,3,0,576,11733),("zero",2,3,0,576,11733),("count",5,6,2,9,8)]
    assert matched_contrasts(rows,list(range(len(rows))))==expected


def test_frozen_ffn_has_no_trainable_values_and_preserves_gradients_to_input():
    t=np.ones((2,1,64),dtype=np.int8); s=np.full((2,1),0.03125,np.float16)
    layer=FrozenDown(t,s)
    assert not list(layer.parameters())
    x=torch.ones(1,64,requires_grad=True)
    layer(x,True).sum().backward()
    torch.testing.assert_close(x.grad,torch.full_like(x,0.0625))
