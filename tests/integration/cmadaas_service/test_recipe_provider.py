"""Read a small Beijing grid with the public MUSIC workflow provider."""

import json
from pathlib import Path

import pandas as pd
import pytest
from cedarkit.plots.workflow.plan import CompileContext

from cedar_graph.data import RekiProvider
from cedar_graph.recipes.workflow_product import select_workflow_product

pytestmark = pytest.mark.cmadaas_service

# Keep the reviewed archive sample separate from reki's rolling service smoke test.
FIXED_START_TIME = pd.Timestamp("2026-08-30T00:00:00Z")


def test_t2m_workflow_loads_through_cmadaas_provider():
    config = Path("~/.config/cedarkit.yaml").expanduser()
    if not config.exists():
        pytest.skip("CMADaaS config ~/.config/cedarkit.yaml not found")

    product = select_workflow_product("cn.t2m")
    plan = product.compile(CompileContext(
        start_time=FIXED_START_TIME, forecast_time="24h",
        params={"style_variant": "cn_summer"},
    ))
    source = {"kind": "cmadaas", "dataset": "cma_gfs_gmf_cmadaas", "config": str(config)}
    with RekiProvider(source) as provider:
        value = plan.execute(provider, registry=product.discovery.ops).outputs["temperature"]

    assert value.name == "cedarkit.t2m"
    assert value.attrs["units"] == "degC"
    assert value.dims == ("latitude", "longitude")
    assert value.height_above_ground.item() == 2
    assert value.sizes["latitude"] > 1
    assert value.sizes["longitude"] > 1
    trace = provider.trace[-1]
    assert trace.dataset_id == source["dataset"]
    assert trace.field_identity["parameter"] == "cedarkit.t2m"
    request = trace.source_reference["request"]
    assert request["fcstEle"] == "TEM"
    assert [float(request[k]) for k in ("minLat", "maxLat", "minLon", "maxLon")] == [39, 41, 115, 117]
    assert json.loads(value.attrs["source_reference"]) == trace.source_reference
    assert "region" not in plan.to_json()
    assert str(config) not in plan.to_json()
    assert provider.cache_info["entries"] == 0
