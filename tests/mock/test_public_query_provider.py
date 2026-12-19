"""Public reki sources preserve raw values and identity through cn.t2m."""

import json
from dataclasses import asdict, replace
from types import SimpleNamespace

import eccodes
import numpy as np
import pytest
import reki
import xarray as xr
from cedarkit.plots.workflow.plan import (
    BoundFieldRequest,
    CompileContext,
    public_request_from_field_request,
)
from cedarkit_query import Query, QueryError, SourceError
from reki.diagnostics import collect_io_metrics

from cedar_graph.data import RekiProvider
from cedar_graph.recipes.workflow_product import select_workflow_product


def _fixture(tmp_path, *, rows=3, columns=4, missing=False):
    path = tmp_path / "arbitrary-name.grib2"
    message = eccodes.codes_grib_new_from_samples("regular_ll_sfc_grib2")
    try:
        for key, value in {
            "centre": 38, "subCentre": 0, "tablesVersion": 4, "localTablesVersion": 0,
            "productionStatusOfProcessedData": 0, "discipline": 0,
            "parameterCategory": 0, "parameterNumber": 0,
            "dataDate": 20260830, "dataTime": 0, "significanceOfReferenceTime": 1,
            "forecastTime": 24, "typeOfLevel": "heightAboveGround", "level": 2,
            "Ni": columns, "Nj": rows, "latitudeOfFirstGridPointInDegrees": 50,
            "latitudeOfLastGridPointInDegrees": 51 - rows, "longitudeOfFirstGridPointInDegrees": 100,
            "longitudeOfLastGridPointInDegrees": 99 + columns, "iDirectionIncrementInDegrees": 1,
            "jDirectionIncrementInDegrees": 1,
        }.items():
            eccodes.codes_set(message, key, value)
        values = np.arange(rows * columns, dtype=float) + 280.
        if missing:
            eccodes.codes_set(message, "bitmapPresent", 1)
            values[0] = eccodes.codes_get(message, "missingValue")
        eccodes.codes_set_values(message, values)
        path.write_bytes(eccodes.codes_get_message(message))
    finally:
        eccodes.codes_release(message)
    # The file location needs no catalog registration. Dataset declares which
    # parameter definitions interpret named business variables in its contents.
    source = {"kind": "file", "path": str(path), "dataset": "cma_gfs_gmf"}
    return source, *_temperature_workflow()


def _temperature_workflow():
    product = select_workflow_product("cn.t2m")
    workflow = product.compile(CompileContext(
        start_time="2026-08-30T00:00:00Z", forecast_time="24h",
        params={"style_variant": "cn_summer", "model": "CMA-GFS"}))
    node = next(item for item in workflow.nodes if item.request is not None)
    request = BoundFieldRequest(node.id, node.request, node.origin)
    return workflow, request, product


def test_product_matches_public_reki_dataset_and_preserves_identity(tmp_path):
    source, workflow, request, product = _fixture(tmp_path)
    public = public_request_from_field_request(request, source=source)
    with reki.from_source(source) as owner:
        field = owner.sel(public.queries).one()
        direct = field.to_xarray()
        expected_reference = json.loads(json.dumps(dict(field.metadata["source"])))
    with RekiProvider(source) as provider:
        assert workflow.check_available(provider).requests[0].status == "available"
        raw = provider.fetch(request)
        assert raw.dims == ("latitude", "longitude")
        assert raw.time.values == np.datetime64("2026-08-30T00:00:00", "ns")
        assert raw.valid_time.values == np.datetime64("2026-08-31T00:00:00", "ns")
        assert raw.step.values == np.timedelta64(24, "h")
        assert raw.height_above_ground.item() == 2
        assert raw.attrs["units"] == "K"
        assert json.loads(raw.attrs["source_reference"]) == expected_reference
        np.testing.assert_array_equal(raw.values, direct.t2m.values[0, 0, 0])
        np.testing.assert_array_equal(raw.values, np.arange(280., 292.).reshape(3, 4))
        result = workflow.execute(provider, registry=product.discovery.ops)
        converted = result.outputs["temperature"]
        np.testing.assert_allclose(converted.values, raw.values - 273.15)
        assert converted.attrs["units"] == "degC"
        assert converted.valid_time.identical(raw.valid_time)
        assert provider.query_reports[0]["overall"]["field_count"] == 1
        assert provider.trace[0].field_identity["parameter"] == "cedarkit.t2m"
        assert provider.trace[0].source_reference == expected_reference
        json.dumps([asdict(trace) for trace in provider.trace])
    assert provider.trace and provider.query_reports
    assert provider.cache_info["entries"] == 0
    with pytest.raises(RuntimeError, match="closed"):
        provider.fetch(request)
    # Returned arrays remain usable after closing their owner.
    np.testing.assert_array_equal(raw.values, np.arange(280., 292.).reshape(3, 4))


@pytest.mark.parametrize(("rows", "columns", "missing"), [(1, 1, False), (3, 4, True)])
def test_provider_agrees_with_both_reki_outputs(tmp_path, rows, columns, missing):
    source, _, request, _ = _fixture(tmp_path, rows=rows, columns=columns, missing=missing)
    public = public_request_from_field_request(request, source=source)
    with reki.from_source(public.source, context=public.context) as owner:
        field = owner.sel(public.queries).one()
        direct = field.to_dataarray(name=request.key.parameter_id)
        expected = field.to_xarray().t2m.squeeze(dim=["time", "step", "height_above_ground"])
        xr.testing.assert_identical(direct, expected.rename(request.key.parameter_id))
    with RekiProvider(source) as provider:
        actual = provider.fetch(request)
        trace = provider.trace[-1]
    assert actual.shape == (rows, columns)
    assert actual.isnull().sum().item() == int(missing)
    np.testing.assert_array_equal(actual.isnull(), direct.isnull())
    reference = json.loads(json.dumps(dict(field.metadata["source"])))
    assert trace.query_report == field.report.to_dict()
    assert trace.field_identity == field.identity.to_dict()
    assert trace.source_reference == reference
    assert json.loads(actual.attrs.pop("cedarkit_query_report")) == trace.query_report
    assert json.loads(actual.attrs.pop("field_identity")) == trace.field_identity
    assert json.loads(actual.attrs.pop("source_reference")) == trace.source_reference
    assert json.loads(actual.attrs.pop("value_encoding")) == dict(field.metadata["value_encoding"])
    xr.testing.assert_identical(actual, direct)


def test_preflight_decodes_no_values_and_cache_is_mutation_safe(tmp_path):
    source, _, request, _ = _fixture(tmp_path)
    with RekiProvider(source) as provider:
        with collect_io_metrics() as metrics:
            assert provider.check_many((request, request)) == ["available", "available"]
        assert metrics.snapshot()["value_decode_count"] == 0
        with collect_io_metrics() as cold:
            values = provider.fetch_many((request, request))
        assert cold.snapshot()["value_decode_count"] == 1
        assert cold.snapshot()["grib_header_scan_count"] == 1
        values[0].values[:] = 999
        values[0].attrs["units"] = "wrong"
        values[0].attrs["field_identity"] = "{}"
        with collect_io_metrics() as hot:
            again = provider.fetch(request)
        assert hot.snapshot()["value_decode_count"] == 0
        assert hot.snapshot()["grib_header_scan_count"] == 0
        xr.testing.assert_identical(again, values[1])
        assert again.attrs["units"] == "K"
        assert json.loads(again.attrs["field_identity"]) == provider.trace[0].field_identity
        assert [trace.status for trace in provider.trace] == ["ok", "cached", "cached"]
        assert provider.trace[1].query_report == provider.trace[0].query_report


def test_missing_file_is_structured_and_never_a_decoded_empty_result(tmp_path):
    source, workflow, request, _ = _fixture(tmp_path)
    with RekiProvider(source) as provider:
        (tmp_path / "arbitrary-name.grib2").unlink()
        assert workflow.check_available(provider).requests[0].status == "missing"
        with pytest.raises(SourceError) as caught:
            provider.fetch(request)
        assert caught.value.code == "resource_not_found"
        assert provider.trace[-1].status == "error"
        assert provider.trace[-1].error_code == "resource_not_found"


def test_absent_field_keeps_cardinality_and_optional_lookup_semantics(tmp_path):
    source, _, request, _ = _fixture(tmp_path)
    query = Query({"parameter": "cedarkit.t", "level_type": "pressure", "level": 850})
    missing = replace(request, key=replace(request.key, query=query, parameter_id="cedarkit.t"))
    with RekiProvider(source) as provider:
        assert provider.check_many((missing,)) == ["missing"]
        with pytest.raises(QueryError) as caught:
            provider.fetch(missing)
        assert caught.value.code == "no_match"
        optional = replace(missing, key=replace(missing.key, cardinality="all"))
        assert provider.fetch(optional) is None
        assert provider.trace[-1].query_report["overall"]["field_count"] == 0


def test_plot_adapter_preserves_single_point_spatial_grid_and_rejects_many_times():
    array = xr.DataArray([[280.]], dims=("latitude", "longitude"), name="cedarkit.t2m",
                         coords={"time": np.datetime64("2026-08-30"),
                                 "latitude": [30.], "longitude": [110.]})
    kwargs = {"report": {}, "identity": {}, "reference": {}}
    field = RekiProvider._plot_array(array, **kwargs)
    assert field.dims == ("latitude", "longitude")
    assert field.shape == (1, 1)
    assert field.time.ndim == 0
    many = xr.concat([array, array.assign_coords(time=np.datetime64("2026-08-31"))], dim="time")
    with pytest.raises(QueryError) as caught:
        RekiProvider._plot_array(many, **kwargs)
    assert caught.value.code == "multiple_matches"


def test_cmadaas_request_evidence_survives_fetch_cache_and_close():
    calls = []

    def get_grid(interface, params):
        calls.append(params.copy())
        grid = xr.DataArray([[280.]], dims=("latitude", "longitude"),
                            coords={"latitude": [40.], "longitude": [116.]}, attrs={"units": "K"})
        return SimpleNamespace(
            ok=True, data=grid.values, lat_count=1, lon_count=1, user_element_name=params["fcstEle"],
            request=SimpleNamespace(request_params=""), to_xarray=lambda: grid,
            metadata={"interface_id": interface, "time": params["time"], "valid_time": params["validTime"],
                      "level_type": params["levelType"], "level": params["fcstLevel"]},
        )

    source = {"kind": "cmadaas", "dataset": "cma_gfs_gmf_cmadaas"}
    _, request, _ = _temperature_workflow()
    client = SimpleNamespace(callAPI_to_gridArray2D=get_grid)
    with RekiProvider(source, client=client) as provider:
        assert provider.check_many([request]) == ["unknown"]
        assert calls == []
        raw = provider.fetch(request)
        cached = provider.fetch(request)

    assert len(calls) == 1
    xr.testing.assert_identical(raw, cached)
    reference = json.loads(raw.attrs["source_reference"])
    assert reference["request"]["fcstEle"] == "TEM"
    assert [trace.status for trace in provider.trace] == ["ok", "cached"]
    for trace in provider.trace:
        assert json.loads(json.dumps(asdict(trace)))["source_reference"] == reference


def test_plot_adapter_preserves_statistics_and_encoding():
    data = xr.DataArray([[1.]], dims=("latitude", "longitude"), name="cedarkit.rainc")
    metadata = {
        "statistical_interval": {"start": "2026-08-30T00:00:00Z", "end": "2026-08-30T06:00:00Z"},
        "value_encoding": {"packingType": "grid_simple", "bitsPerValue": 16},
    }
    value = RekiProvider._plot_array(data, report={}, identity={}, reference={}, metadata=metadata)
    for name, expected in metadata.items():
        assert json.loads(value.attrs[name]) == expected
