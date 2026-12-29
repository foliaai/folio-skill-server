# Skill Server · 验收与测试先行

[返回 RFC-001](https://github.com/foliaai/folio-aks-server/blob/dev/docs/proposals/RFC-001-knowledge-mcp/README.md) · [实测与待验项](https://github.com/foliaai/folio-aks-server/blob/dev/docs/proposals/RFC-001-knowledge-mcp/00_shared/07_local_validation.md)

以下是验收标准与测试草案，不是测试结果。

[设计](01_design.md) · [跨系统](https://github.com/foliaai/folio-aks-server/blob/dev/docs/proposals/RFC-001-knowledge-mcp/00_shared/05_acceptance_overview.md)。拟复用 `tests/mcp_fakes.py` 和现有 API、HTTP 传输测试；`gateway` 为拟建夹具，使用本地协议服务记录请求归属，测试数据不使用真实身份。测试草案未执行。

| ID | 优先级 | Given | When | Then |
| --- | --- | --- | --- | --- |
| AC-SKL-001 | P0 | 登录管理员和内置项 | 访问管理与旧视图，遍历写入口 | 只在显式管理视图出现，不可更改；外部服务不受影响 |
| AC-SKL-002 | P0 | 两个授权并发、正文超过旧截断阈值 | 调用同一服务和外部对照工具 | 身份、来源不串，结构化结果完整，外部调用无授权头 |
| AC-SKL-003 | P0 | 拒绝、暂不可用、错配响应 | 网关映射 | 不混淆错误类别，不重试、不中转到旧工具 |
| AC-SKL-004 | P1 | 六项清单和固定业务耗时 | 暖态发现、调用及服务重启 | 仅有效版本可用，额外 P95 ≤300ms；旧数据面不含内置项 |

```python
import asyncio
import pytest

@pytest.mark.ac("AC-SKL-001")
async def test_readonly(gateway):
    assert (await gateway.management_view()).builtin.read_only
    assert not (await gateway.legacy_view()).builtin
    assert set(await gateway.admin_write_statuses()) == {403, 409}
    assert await gateway.edit_external() == 200

@pytest.mark.ac("AC-SKL-002")
async def test_call_boundary(gateway):
    a, b = await asyncio.gather(gateway.read("A"), gateway.read("B"))
    assert (a.owner, b.owner) == ("A", "B")
    assert len(a.text) == 21000 and a.sources[0].file_id == "file-A"
    assert "x-folio-knowledge-grant" not in await gateway.external_headers()

@pytest.mark.ac("AC-SKL-003")
@pytest.mark.parametrize("kind,expected", [
    ("deny", "FORBIDDEN"), ("offline", "GATEWAY_UNAVAILABLE"),
    ("wrong-call", "RESULT_MISMATCH"),
])
async def test_error(gateway, kind, expected):
    assert (await gateway.simulate(kind)).code == expected
    assert gateway.external_calls == 0

@pytest.mark.ac("AC-SKL-004")
async def test_warm_connector(gateway):
    assert not await gateway.builtin_in_legacy_export()
    assert await gateway.overhead_p95_ms(samples=200) <= 300
```

性能用例在同网段专用任务测量，不作为共享 CI 机器的毫秒断言。对照 `tests/test_mcp_api.py`、`test_mcp_http_transport.py` 和 `test_mcp_naming.py`；覆盖发现返回第七项、初始化失败、同名预检和取消后复用。
