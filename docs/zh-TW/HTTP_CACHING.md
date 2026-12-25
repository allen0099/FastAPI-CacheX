# HTTP 快取 {#http-caching}

`@cache` 裝飾器會快取 FastAPI GET 路由的回應（並以它們回應 HEAD），並替你處理 `Cache-Control`、`ETag` 與 `If-None-Match`。本頁說明如何使用它；[快取流程](CACHE_FLOW.md)則說明請求內部發生了什麼。

完整可執行範例（英文）：[`examples/http_cache.py`](https://github.com/allen0099/FastAPI-CacheX/blob/master/examples/http_cache.py)。

## `@cache` 裝飾器 {#the-cache-decorator}

以下是 [`examples/http_cache.py`](https://github.com/allen0099/FastAPI-CacheX/blob/master/examples/http_cache.py) 的路由（程式碼註解為英文）：

<!-- fmt:off -->
```python
--8<-- "examples/http_cache.py:routes"
```
<!-- fmt:on -->

`ttl=60` 會在 60 秒內提供儲存的回應，`no_cache=True` 讓用戶端每次都重新驗證，`private=True` 則讓回應不存入共用的後端。`no_store=True` 讓回應不存入任何快取；所有選項列在 [Cache-Control 指令](#cache-control-directives)。

只有 GET 請求會被快取，HEAD 則以 GET 的項目回應（見 [HEAD 請求](#head-requests)）；其他方法照常執行 handler。handler 不需要宣告 `Request` 參數：缺少時裝飾器會自動加上。如果尚未設定任何後端，`@cache` 會改用 `MemoryBackend`，並在每個行程記錄一次警告（見[後端](BACKENDS.md#in-memory-default)）。

### 裝飾器順序 {#decorator-order}

`@cache` 必須寫在路由裝飾器（`@app.get(...)`、`@router.get(...)`）的**下方**，緊貼在函式上方。Python 由下而上套用裝飾器，而 FastAPI 註冊的是傳到路由裝飾器的那個函式。若 `@cache` 寫在上方，FastAPI 註冊的是未經裝飾的 handler，永遠不會呼叫快取包裝函式：路由照常運作，但什麼都不會被快取，不會送出 `Cache-Control` 或 `ETag` 標頭，也不會有任何警告。

```python
# ✅ 會快取：FastAPI 註冊的是 @cache 的包裝函式。
@app.get("/items")
@cache(ttl=60)
async def items(): ...


# ❌ 不會快取：FastAPI 註冊的是原本的函式，包裝函式永遠不會被呼叫。
@cache(ttl=60)
@app.get("/items")
async def items(): ...
```

`app.add_api_route(path, cache(ttl=60)(handler))` 也是一樣：傳入裝飾後的函式，而不是原本的函式。

## Cache-Control 指令 {#cache-control-directives}

`@cache` 有兩個角色：替瀏覽器與中間層（CDN、反向代理）寫出 `Cache-Control` 標頭，以及在後端維護自己的伺服器端快取。大部分指令只影響前者：它們會寫進標頭，但不論有沒有設定，伺服器端快取的行為都一樣。

| 指令                     | 設定方式                                 | 寫入標頭           | 對伺服器端快取的影響                                                                                           |
|--------------------------|------------------------------------------|--------------------|----------------------------------------------------------------------------------------------------------------|
| `max-age`                | `ttl=N`                                  | :white_check_mark: | `N` 秒內直接回傳已儲存的回應，不執行 handler（`ttl=0` 或未設定：不儲存任何內容）。                                   |
| `no-cache`               | `no_cache=True`                          | :white_check_mark: | 每個請求都執行 handler；回應仍會儲存，`If-None-Match` 相符時回 304。                                            |
| `no-store`               | `no_store=True`                          | :white_check_mark: | 不讀取也不儲存，也不設定 ETag。                                                                                |
| `private`                | `private=True`                           | :white_check_mark: | 完全不經過後端；每個請求都執行 handler，ETag 重新驗證仍有效。                                                   |
| `public`                 | `public=True`                            | :white_check_mark: | 帶有 `Authorization` 或 Session 資料的請求仍會使用後端（否則會繞過後端）。                                     |
| `immutable`              | `immutable=True`                         | :white_check_mark: | 無（僅寫入標頭）。                                                                                             |
| `must-revalidate`        | `must_revalidate=True`                   | :white_check_mark: | 無（僅寫入標頭）。                                                                                             |
| `stale-while-revalidate` | `stale="revalidate", stale_ttl=N`        | :white_check_mark: | 預設僅寫入標頭；設定 `serve_stale=True` 後，會先以過期的項目回應，之後再執行 handler。見[提供過期的回應](#serving-stale-responses)。 |
| `stale-if-error`         | `stale="error", stale_ttl=N`             | :white_check_mark: | 預設僅寫入標頭；設定 `serve_stale=True` 後，handler 失敗時會改以過期的項目回應。見[提供過期的回應](#serving-stale-responses)。 |
| `s-maxage`               | `s_maxage=N`                             | :white_check_mark: | 無（僅寫入標頭）：已儲存的回應仍在 `ttl` 之後到期。                                                            |
| `proxy-revalidate`       | `proxy_revalidate=True`                  | :white_check_mark: | 無（僅寫入標頭）。                                                                                             |
| `no-transform`           | `no_transform=True`                      | :white_check_mark: | 無（僅寫入標頭）。                                                                                             |
| `must-understand`        | —                                        | :x:                | —                                                                                                              |

`s-maxage` 與 `proxy-revalidate` 是給共用快取（CDN 或反向 proxy）看的，因此 `s_maxage` 可以讓共用快取保留回應的時間與瀏覽器不同，不論有沒有設定 `ttl`：`@cache(ttl=60, s_maxage=300)` 會送出 `max-age=60, s-maxage=300`。只給單一呼叫者的回應（回應設定 Cookie，或回應帶有憑證的請求時所送出的 `private` 標頭）不會帶這兩個指令，而且把任一個與 `private=True` 一起使用，會在套用裝飾器時被拒絕。`no-transform` 則在所有情況下都會送出。`must-understand` 不會產生：它應該與 `no-store` 一起出現，而 `no_store=True` 只會單獨送出 `no-store`。遵守 `s-maxage` 的共用快取也會把回應視為帶有 `proxy-revalidate`（RFC 9111 §5.2.2.10），因此不會提供過期的回應：此時 `stale=...` 只對瀏覽器有效。

`no_cache=True` 與 `no_store=True` 會取代標頭的其餘內容：使用 `no_cache` 時只送出 `no-cache`（若有設定，再加上 `must-revalidate`、`proxy-revalidate` 與 `no-transform`），使用 `no_store` 時只送出 `no-store`。其他參數如何組合，請見[快取流程](CACHE_FLOW.md#2-cache-control-directives)。

`no_store=True` 搭配其他任何快取參數（`ttl`、`stale`、`no_cache`、`public`、`private`、`immutable`、`must_revalidate`、`s_maxage`、`proxy_revalidate`、`no_transform`）時，套用裝飾器時 `@cache` 會發出指向你 `@cache(...)` 那一行的 `UserWarning`：`no_store` 會覆蓋這些參數，警告會列出它們。

不帶參數的 `@cache()`，既沒有 `ttl` 也沒有任何指令，不會儲存任何內容，也沒有自己的 `Cache-Control`。它會加上 ETag，以 `304` 回應相符的 `If-None-Match`，並保留 handler 自己的 `Cache-Control`（沒有就不送）。與其他路由一樣，設定 Cookie 的回應，或回應帶有 `Authorization` 或 Session 資料的請求時，仍會送出 `private`。

### 請求的 `Cache-Control` 會被忽略 {#the-requests-cache-control-is-ignored}

用戶端自己送出的 `Cache-Control` 請求標頭（例如瀏覽器強制重新整理時送出的 `no-cache`、`max-age=0` 等）不會改變 `@cache` 的行為。這是刻意的設計：若請求標頭能繞過快取，任何用戶端都能讓每個請求直接打到你的 handler。條件式請求仍會處理：`If-None-Match` 相符時回 304。

路由可以用 `client_cache_control` 選擇開放，適用於內部 API 或你信任的呼叫端：

```python
def is_staff(request: Request) -> bool:
    # request.state.user：由你自己的驗證中介軟體設定
    return request.state.user.is_staff


@app.get("/report")
@cache(ttl=300, client_cache_control=is_staff)  # 或 True，對所有用戶端開放
async def report() -> dict: ...
```

| 請求的 `Cache-Control` | 路由的行為 |
|---|---|
| `no-cache` 或 `max-age=0` | 執行 handler，並以新的回應取代快取項目，之後的請求也會拿到它。 |
| `no-store` | 執行 handler，但不讀取也不寫入後端；快取項目維持原狀。 |
| 其他 | 和原本一樣忽略。 |

這個 callable 接收請求並回傳該呼叫端是否獲准，而且只有在請求帶有上述指令時才會被呼叫。它必須是一般函式，不能是 `async`（裝飾器會拒絕），而且只有回傳 `True` 本身才會開放路由。`Pragma: no-cache` 不會被讀取。從不讀取後端的路由（`private=True`、沒有正的 `ttl`，或帶有憑證而繞過後端的請求）不受影響。設定 `client_cache_control=True` 後，任何用戶端都能讓每個請求執行 handler，這正是預設行為要防止的；請只用在可以接受這件事的路由上。

## 快取命中時的行為 {#cache-hit-behavior}

當快取項目仍有效（在 TTL 內）時：

- **預設行為**：直接回傳快取的內容，連同 handler 當初產生的狀態碼與標頭（重複送出的標頭會保留每一行），不會重新執行端點的 handler
- **帶有 `If-None-Match` 標頭**：ETag 相符時回傳 HTTP 304 Not Modified
- **使用 `no-cache` 指令**：先以新產生的內容強制重新驗證，再決定是否回 304
- **使用 `private=True`**：不從共用後端讀取，也不寫入；每次都執行 handler，只有 `If-None-Match` 重新驗證有效
- **未設定 `ttl`**（`ttl=None`）：與 `private=True` 相同，不從後端讀取，也不寫入。每個請求都會執行 handler，只有當 `If-None-Match` 與新產生的回應相符時才回 304，因此內容變更後，舊的 ETag 永遠不會得到 304
- **使用 `ttl=0`**：送出 `max-age=0`，其餘行為與 `ttl=None` 相同。負數、非 `int`（例如 `1.5` 或 `True`）或超過 `MAX_TTL`（見 [TTL 值](BACKENDS.md#ttl-values)）的 `ttl`，都會在套用裝飾器時以 `TTLTypeError` 或 `TTLValueError` 拒絕；兩者都是 `CacheXError` 的子類別，也與後端拋出的例外相同（見 [TTL 值](BACKENDS.md#ttl-values)）
- **使用 `timedelta`**：`ttl=timedelta(minutes=5)` 等同於 `ttl=300`，`stale_ttl` 也一樣；帶有小數秒的 `timedelta` 會像 `float` 一樣被拒絕

### 命中時仍會執行的部分 {#what-still-runs-on-a-hit}

「不執行 handler」指的只有路由函式本身：

- **依賴項在每個請求都會執行，不論命中與否。** FastAPI 會先解析依賴項，再呼叫路由函式，而 `@cache` 包的只有那個函式。在依賴項中開啟的資料庫 session 在命中時也會開啟；計數或限流的依賴項也會把命中算進去。每位使用者各自的 key builder 正是依賴這一點：它們讀取依賴項放進 `request.state` 的內容。依賴項設定的標頭與 cookie 也會隨命中的回應送出（它們如何影響儲存，見[帶有憑證的請求](#requests-with-credentials)）。
- **handler 加入的背景任務只在未命中時執行。** 命中時路由函式不會執行，因此不會有任何東西加進它的 `BackgroundTasks`，handler 回傳的 `Response.background` 也不會隨項目儲存。依賴項透過自己的 `BackgroundTasks` 參數加入的任務則在命中時也會執行，因為依賴項執行了。
- **中介軟體**與任何請求一樣，包在整個流程外面執行。

因此，每個請求都必須做的事（稽核、限流、驗證身分）請放在依賴項或中介軟體；屬於產生回應的事（寄出相關的電子郵件）請放在 handler。

### `Age` 標頭 {#the-age-header}

由已儲存項目回應的回應會帶有 `Age` 標頭：從 `@cache` 儲存它起經過的整數秒數（RFC 9111 §5.1）。這包括快取命中，以及依已儲存項目的 ETag 回應的 304。`Cache-Control` 仍然是 `max-age=<ttl>`，瀏覽器或 CDN 會從中扣掉 `Age`（RFC 9111 §4.2.3），因此在 60 秒 ttl 的第 50 秒時送出的回應，下游最多只會再重複使用 10 秒。沒有 `Age` 時，在項目即將過期前的命中會讓下游重新計時，內容最多可能被重複使用到 ttl 的兩倍。

```
GET /items  → 200, Cache-Control: max-age=60，沒有 Age（handler 有執行）
GET /items  → 200, Cache-Control: max-age=60, Age: 42（儲存後 42 秒送出）
```

項目的儲存時間取自儲存它的行程的系統時鐘，而由送出它的行程讀取，因此 `Age` 會限制在 `0`–`ttl` 之間，以防兩台主機的時鐘不一致。handler 有執行時（未命中、`no_cache=True`、繞過後端的請求）不會送出 `Age`；0.3.9 之前的版本儲存的項目沒有記錄時間，也不會送出。handler 自己設定的 `Age` 標頭不會被儲存。

只有成功的回應會被儲存。handler *回傳* 非 2xx 狀態的回應（例如 `Response(..., status_code=404)`）會原樣傳出、永不快取，因此暫時性的錯誤不會取代或污染上一筆正常的項目。`206 Partial Content` 同樣排除在外，因為它的本文只對產生它的那個 `Range` 請求有意義。

讀回的項目也會以相同的規則檢查，讓其他能寫入快取伺服器的人無法使路由以重新導向、Cookie 或夾帶的標頭行回應。狀態碼不在此列的項目、帶有 `Set-Cookie` 或無效標頭名稱的項目，以及標頭值含有 CR、LF、NUL 或非 latin-1 字元的項目，都視為未命中：handler 會執行，並以它的回應取代該項目。本文與其他標頭仍會照儲存的內容重播，因此請只讓你的應用程式能連到快取伺服器（#658）。

屬於單一呼叫者的回應同樣不會被儲存（#296）：

- **請求帶有 `Authorization` 或 Session 資料。** 依照 RFC 9111 §3.5 對共用快取的要求，這類請求會像 `private=True` 一樣繞過後端：不讀取也不寫入，handler 照常執行，`If-None-Match` 與新產生的回應比對。回應（以及 304）會以 `private` 取代 `public` 送出，並保留裝飾器的其他指令（`s-maxage` 與 `proxy-revalidate` 除外；`no_cache` 路由則為 `private, no-cache`），讓 CDN 或代理也不會儲存它。`public=True` 的路由不受此限。設定 `cache_authorized=True` 且鍵能辨識呼叫者的路由（見[需驗證身分的端點](#authenticated-endpoints)）會為這類請求讀寫後端，但回應仍帶有 `private`：項目只在後端依呼叫者區分，CDN 則只以 URL 為鍵（0.3.9 之前會原樣送出裝飾器的標頭，#372）。哪些請求算是帶有憑證，列在[帶有憑證的請求](#requests-with-credentials)。`must_revalidate=True` 不會解除繞過：RFC 9111 允許共用快取在 `must-revalidate` 下重複使用這類回應，但本函式庫要求明確選擇啟用。沒有正數 `ttl` 的路由本來就不經過後端，但它對這類請求的回應仍會加上 `private`（0.3.9 之前不會加，#362）；`private=True` 的路由本來就會送出 `private`。請求「帶有 Session 資料」是指在任何 Session 中介軟體（例如 Starlette 的 `SessionMiddleware`）下 `request.session` 不是空的。空的 Session 不算，單獨的 `Cookie` 標頭也不算。使用 starsessions 時，`@cache` 檢查時尚未載入的 Session（依賴項沒有呼叫 `load_session()`，也沒有 `SessionAutoloadMiddleware`），在請求帶有 Session cookie 時算是 Session 資料，因為 handler 仍可能載入它；沒帶時則不算。0.7.3 中這類路由會回應 500，更早的版本則讓它的每個請求都繞過後端（#679）。handler 或依賴項若寫入 Session（例如 CSRF 權杖或訪客 ID），回應會以 `private` 送出且不會儲存，因為 Session 中介軟體會替它加上 `Set-Cookie`。0.7.2 之前它會被儲存並提供給之後的訪客；0.7.2 仍會放過由依賴項寫入的、或寫回 Session 原有值的情況（#653）。Starlette 1.0 起會記錄每一次寫入 Session 的動作；不記錄寫入的 Session（Starlette 1.0 之前，或以一般 `dict` 存放的自訂中介軟體）只要不是空的就視為已寫入，因為 Starlette 1.0 之前會在每個這類回應加上 `Set-Cookie`。因此在這些版本上，帶有 Session 資料的請求，其回應一律不會儲存，設定 `cache_authorized=True` 也一樣。starsessions 在 Session 載入且不是空的時候，也會在每個回應送出它的 cookie，但 `@cache` 能判斷那個 cookie 是否只是送回同一個 Session ID：Session 在請求之前已存在於 store、請求送出的正是那個 ID，而且依賴項（與 store 比對：對 `public` 或 `cache_authorized` 路由的 GET 會多讀一次）與 handler 都沒有改動它。這樣的回應會儲存並以 `private` 送出；`public` 路由也一樣，與 Starlette 1.0 的 Session 相同，因為它的回應必須對每個人都相同。新的 Session、重新產生的 ID，或依賴項與 handler 的寫入，仍視為已寫入（#681）；清空原本有資料的 Session 也算，因為 starsessions 會因此刪除 cookie（#682）。有些寫入 `@cache` 看不到，回應可能不帶 `private`，但 Session 中介軟體仍會加上 `Set-Cookie`（#666）：一是在 `@cache` 返回之後才發生的寫入，例如 `scope="function"` 的 `yield` 依賴項在收尾階段，或中介軟體在 `call_next()` 之後的寫入；二是 Session 不記錄寫入時（Starlette 1.0 之前，或自訂中介軟體的一般 `dict`；starsessions 則能辨識），由依賴項清空原本有資料的 Session。這類路由請設定 `no_store=True`，或不要使用 `@cache`。只設定 `private=True` 並不夠：搭配 `no_cache=True` 時，以及回應為錯誤狀態碼時，都不會送出 `private`。0.3.9 之前只有 `Authorization` 會觸發繞過，讀取 Session 的路由只加上 `@cache` 時，會把一位訪客的回應提供給下一位（#319）。0.5.0 之前，已移除的 `FastAPICacheXSessionMiddleware` 載入的 Session（來自 `X-Session-Token`、Bearer 權杖或它的 Cookie）也算，請參閱[遷移至 0.5.0](MIGRATING_0_5.md#cache-session-token)。會讀取後端的路由第一次繞過時，會以 `WARNING` 等級記錄（見[帶有憑證的請求](#requests-with-credentials)）。
- **handler 自己的 `Cache-Control` 含有 `private` 或 `no-store`**（完整指令，不分大小寫）。回應照常送出但不儲存，而且 handler 的標頭會原樣送出，不會被裝飾器的標頭取代。
- **回應設定了 cookie。** 回應照常送出（包含 `Set-Cookie`），但不儲存；它（以及 304）會以 `private` 取代 `public` 送出並保留其他指令（`s-maxage` 與 `proxy-revalidate` 除外），讓下游的共用快取也不會儲存它。針對新產生回應的 304 同樣帶有 `Set-Cookie`，handler 的背景任務也照常執行（0.4.1 之前，繞過後端的請求與 `no_cache` 路由的 304 會遺失兩者，#233）。

後兩種情況下，該鍵下已儲存的項目保持不變，而找到有效項目的請求仍會在 handler 執行前由該項目回應。handler 自己的 `private`／`no-store` 標頭一律優先，`no_store=True` 仍只送出 `no-store`。每次略過都會以 `DEBUG` 等級記錄。

handler 回傳一般資料而非 `Response` 時，得到的處理與沒有 `@cache` 時相同：回傳值會經過路由的 response model 驗證與過濾（明確宣告的，或由回傳型別註記推斷，並套用 `response_model_*` 選項），套用路由的 `status_code`，而在注入的 `response: Response` 參數上設定的狀態碼與標頭也會保留。

依賴項在 FastAPI 共用的 `Response` 上設定的標頭與 cookie，會以本次請求的值送到用戶端，未命中、命中與 304 皆然，不論 handler 是否宣告 `response: Response`。它們不會隨項目儲存，因此 `X-RateLimit-Remaining` 這類標頭不會重播寫入快取那次請求的值。依賴項帶有 `private` 或 `no-store` 的 `Cache-Control`，以及依賴項設定的 cookie，都與 handler 自己設定的視為相同：回應不會儲存，並以依賴項的標頭或 `private` 送出，命中與 304 也一樣。依賴項其他的 `Cache-Control` 與 handler 自己的視為相同：裝飾器的會取代它，不帶參數的 `@cache()` 則保留它。依賴項設定的狀態碼會送出，但回應不會寫入後端，因為它可能只適用於該次請求；命中時沿用儲存的狀態碼。handler 自己加到 `response` 上的標頭，以及它設定的狀態碼，則屬於儲存的回應；handler 設定了依賴項也設定過的標頭時，送出的是 handler 的值，命中時也一樣。handler 刪除依賴項的標頭，只在它執行時才有效。FastAPI 本身只在 handler 回傳一般資料時合併這些標頭；`@cache` 也會把依賴項的標頭加到 handler 自己回傳的 `Response` 上。0.4.1 之前，沒有宣告 `response: Response` 參數的 handler 會遺失它們，有宣告的則會重播寫入快取那次請求的標頭（#233）。

> [!NOTE]
> 因此，每次請求都設定 cookie 的依賴項（例如套用到整個應用程式的 CSRF 或 session 更新依賴項），會讓它套用到的每個 `@cache` 路由都不寫入後端。請只把它套用到需要的路由，或只在 cookie 改變時才設定。

### HEAD 請求 {#head-requests}

接受 HEAD 的路由會得到與 GET 相同的處理（#253）。`@app.get` 只註冊 GET，因此要列出兩個方法：

```python
@app.api_route("/items", methods=["GET", "HEAD"])
@cache(ttl=60)
async def list_items() -> list[str]: ...
```

HEAD 請求會讀取 GET 以同一個快取鍵儲存的項目，這是 RFC 9110 §9.3.2 所允許的：命中時它會得到儲存的狀態碼與標頭、`ETag`、`Age` 以及儲存的本文的 `Content-Length`，不會執行 handler；相符的 `If-None-Match` 則得到 304。快取鍵與 GET 會得到的相同：自訂的 `key_builder` 被呼叫時，請求的方法會是 `GET`。`vary`、憑證、`private`、`no_store` 與依賴項的標頭都與 GET 相同。

未命中時 handler 會執行，它的回應得到與 GET 相同的 `Cache-Control` 與 `Vary` 處理，`ETag` 與 `Content-Length` 則依它實際產生的內容計算：對 HEAD 省略本文的 handler，送出的是空本文的值。這個回應不會儲存，否則之後的 GET 會拿到空的本文。伺服器會丟棄每個 HEAD 回應的本文。`invalidate()` 建立的是 GET 的快取鍵，因此也會清除 HEAD 讀取的項目。

0.5.0 之前，已接受 HEAD 的路由每次收到 HEAD 請求都會執行 handler，也不會加上這些標頭；現在命中時不會執行 handler。

### 同時發生的未命中 {#concurrent-misses}

預設情況下，每個未命中的請求都會執行 handler：20 個同時送到冷鍵的請求，或在項目剛過期時抵達的請求，會執行 20 次。`coalesce=True` 讓每個行程對每個快取鍵只執行一次：

```python
@app.get("/report")
@cache(ttl=60, coalesce=True)
async def report() -> dict[str, int]: ...
```

第一個未命中的請求照常產生回應。在它執行期間未命中同一個快取鍵的請求，會等它回應後再讀取一次後端，並以儲存的項目回應，`ETag`、`Age` 與 304 的處理與一般命中相同（#252）。若第一個回應沒有儲存（它設定了 cookie、是 `private` 或 `no-store`、狀態碼是錯誤或由依賴項設定、是串流回應，或 handler 拋出例外），每個等待中的請求會自己執行 handler，而且是同時執行，不會一個接一個排隊。

- 只會合併同一個行程內的請求，不會在後端加鎖：每個 worker 對每個冷鍵仍會執行一次 handler。若要讓所有 worker 合計只執行一次，請使用 [`coalesce="distributed"`](#across-workers)。
- 等待中的請求會等到第一個請求的 handler 結束，沒有另外的逾時。
- 無法讀取後端時（後端中斷，且為 `fail_open=True`），等待中的請求不會再讀一次後端。若第一個請求同樣無法讀取後端，等待中的請求會直接拿到它的回應（前提是該回應原本可以儲存），以 `MISS` 回應、原因為 `read-failed`，因此每個 worker 中每個鍵仍只執行一次 handler。0.6.4 之前每個請求都會各自執行。
- HEAD 請求會等待同一個快取鍵正在執行的 GET，但永遠不會讓其他請求等它，因為它的回應不會儲存。
- 它需要正的 `ttl`。搭配永遠不會以儲存的項目回應的 `private=True` 或 `no_cache=True` 時，裝飾器會拋出 `CacheXError`；搭配 `no_store=True` 時則會被忽略，並發出一般的警告。帶有憑證而繞過後端的請求不會被合併。

#### 跨 worker {#across-workers}

多個 worker 共用同一個 Redis 或 Memcached 時，`coalesce="distributed"` 讓所有 worker 對每個快取鍵合計只執行一次 handler：

```python
@app.get("/report")
@cache(ttl=60, coalesce="distributed")
async def report() -> dict[str, int]: ...
```

在單一行程內，它的行為與 `coalesce=True` 完全相同。此外，在所屬行程中領頭的請求會在執行 handler 之前，對快取鍵取得一個 [`CacheLock`](LOCK.md)，並在回應之後釋放。這段期間在其他 worker 未命中的請求，會等到這個鎖消失，再讀取一次後端，並以儲存的項目回應。

- **成本。** 沒有其他請求正在產生的未命中，會多出兩次後端往返：取得鎖與釋放鎖；HEAD 的未命中多出一次，用來查看鎖。命中不會多出任何往返。等待中的請求會輪詢這個鎖：第一次查看後 50 毫秒再看一次，之後間隔逐漸拉長，最長半秒。
- **沒有儲存時。** 若第一個回應沒有儲存，每個等待中的請求會自己執行 handler，而且不取得鎖，因此跨 worker 的請求也不會一個接一個排隊。
- **鎖的存活時間。** handler 執行期間鎖會自動續期，不論執行多久。若 worker 異常終止，鎖會在 30 秒內到期，等待它的請求接著會執行 handler。
- **等待有上限。** 請求最多等待其他 worker 30 秒，之後會記錄一則警告並自己執行 handler，因此某個 worker 的 handler 卡住時，其他 worker 對同一個網址的未命中在它卡住期間各會延遲 30 秒，而不會跟著卡住。在同一個行程內，等待中的請求仍會等到第一個請求的 handler 結束，與 `coalesce=True` 相同。
- **後端錯誤。** 若無法取得或讀取鎖，請求會不帶鎖執行 handler；設定 `fail_open=False` 時則會拋出錯誤。
- **不涵蓋的情況。** 由 `client_cache_control` 放行而略過項目的請求不會取得鎖。在另一個 worker 儲存並釋放之前剛讀過後端的請求，仍可能再執行一次 handler。
- 鎖儲存在 `lock:` 加上快取鍵的鍵之下，與項目放在一起。刪除它（`backend.clear()`，或符合它的 `clear_pattern`）只會讓第二個 worker 也產生回應。記憶體後端只有一個行程，`coalesce="distributed"` 在那裡只會增加鎖的成本，而且鎖在持有期間會佔用 `max_entries` 的一個名額（它不會被淘汰，因此可能讓快取超過上限）。

搭配 `serve_stale=True` 與 `stale="revalidate"` 時，同一個鎖讓同一時間只有一個 worker 更新過期的項目；其他 worker 會略過自己的更新。

### 提供過期的回應 {#serving-stale-responses}

預設情況下，`stale=` 與 `stale_ttl=` 只會把 `stale-while-revalidate` 或 `stale-if-error` 寫進 `Cache-Control`，給下游的快取使用。設定 `serve_stale=True` 後，這台伺服器自己的快取也會照做：

```python
@app.get("/report")
@cache(ttl=60, stale="revalidate", stale_ttl=300, serve_stale=True)
async def report() -> dict: ...
```

快取項目會保留 `ttl + stale_ttl`（這裡是 360 秒）。前 `ttl` 秒是一般的命中；之後的 `stale_ttl` 秒內：

| `stale=` | 項目超過 `ttl` 之後，請求會得到 |
|---|---|
| `"revalidate"` | 立刻得到已儲存的回應。handler 在該回應送出之後才執行，結果會取代快取項目，因此沒有人需要等待 handler。 |
| `"error"` | 先執行 handler。若它拋出例外或回應 5xx 狀態碼，就改送已儲存的回應；否則照常儲存並送出新的回應。 |

過期的回應會帶有大於 `ttl` 的 `Age`，設定 `debug_header=True` 時還會有 `X-Cache: STALE`。超過 `ttl + stale_ttl` 後項目就不存在了，請求會是一般的未命中。

使用 `stale="revalidate"` 時：

- 更新是「發現項目過期的那個請求」的背景工作。handler 執行時該請求的依賴仍然開啟，請求的其他背景工作照常執行，接收 `BackgroundTasks` 的 handler 會拿到同一個物件。以 `Depends(..., scope="function")` 宣告的依賴在那時已經關閉；需要這種依賴的 handler 不應該把 `stale="revalidate"` 與 `serve_stale` 一起使用。
- 每個行程中，同一個鍵一次只會有一個更新在執行。有多個 worker 時，每個 worker 可能各執行一個，除非路由設定了 [`coalesce="distributed"`](#across-workers)。
- `HEAD` 請求會以過期的項目回應，但不會啟動更新，因為它的回應不會被儲存。
- 若更新失敗（handler 拋出例外，或它的回應屬於不會被儲存的那一類），會記錄一則警告（[每分鐘最多一次](#log-throttling)），過期的項目維持原狀，下一個請求會再試一次。

使用 `stale="error"` 時，低於 500 的 `HTTPException` 是 handler 的答案，會原樣送出：404 不算失敗。應用程式以 `add_exception_handler` 註冊了處理函式的例外也一樣，因為應用程式會把它轉成自己的回應。沒有過期項目可用時（冷鍵，或已超過保留時間），錯誤會原樣送出。改用過期項目回應時會記錄一行警告，[每分鐘最多一次](#log-throttling)。搭配 `coalesce=True` 時，同時發現項目過期的請求只會執行一次 handler，和未命中時一樣。

`serve_stale=True` 需要 `stale`、`stale_ttl` 與正的 `ttl`，而且不能與 `private=True`、`no_cache=True` 或 `must_revalidate=True` 一起使用，因為它們不允許過期的回應。項目是否超過 `ttl`，是依照與它一起儲存的時間、以回應請求的那台伺服器的時鐘來判斷；時鐘相差幾秒的伺服器，對項目何時過期（stale）的判斷也會相差那麼多。

維運這種路由時有兩件事要知道。項目會在後端保留 `ttl + stale_ttl`，因此把 `serve_stale` 關掉之後，先前寫入的項目在超過 `ttl` 後最多還會被當成一般命中提供 `stale_ttl` 那麼久；若這會造成問題，請清除該路由的項目。另外，[監控路由](#monitoring-routes)會在後端保留項目的期間都把它回報為有效，不論是否已過期（stale）。

### 分辨命中與未命中 {#telling-a-hit-from-a-miss}

回應本身看不出 handler 是否執行過，除非在 handler 裡加計數器。`debug_header=True` 會在路由回傳的每個 GET 或 HEAD 回應送出 `X-Cache`（拋出 `HTTPException` 產生的錯誤回應則沒有）：

```python
@app.get("/items")
@cache(ttl=60, debug_header=True)
async def items() -> list[str]: ...
```

| `X-Cache` | 意義 |
|-----------|------|
| `HIT`     | 以儲存的項目回應：沒有執行 handler 的 200，或對應該項目 ETag 的 304。 |
| `MISS`    | 查過後端，且 handler 執行了：冷鍵或已過期的鍵、`no_cache=True`，或回應沒有儲存（設定了 cookie、錯誤狀態碼、串流本文）。 |
| `BYPASS`  | 既沒有讀取也沒有寫入後端：`no_store=True`、`private=True`、沒有正的 `ttl`、路由不讓它進入後端的[帶有憑證的請求](#requests-with-credentials)，或請求帶有 `no-store` 且路由設定了 `client_cache_control`。 |
| `REFRESH` | 在設定了 [`client_cache_control`](#the-requests-cache-control-is-ignored) 的路由上，請求的 `no-cache` 或 `max-age=0` 略過了快取項目：handler 已執行，它的回應取代了該項目，除非那是不會被儲存的回應（見 `MISS`）。 |
| `STALE`   | 在設定了 [`serve_stale`](#serving-stale-responses) 的路由上，以超過 `ttl` 的項目回應：立刻回應、之後再執行 handler（`stale="revalidate"`），或因為 handler 失敗（`stale="error"`）。 |

預設關閉，因為它會向用戶端透露伺服器快取了什麼；請在開發時或內部路由上開啟。這個標頭不會隨項目儲存，並會取代 handler 自己設定的 `X-Cache`。加上 `X-Cache-Reason`（見下）後，它還會透露請求帶有 session 資料，或後端發生了錯誤。其他方法不會得到這個標頭，就像它們也不會得到 `Cache-Control`。

#### 為什麼回應沒有被快取 {#why-not-cached}

`BYPASS`，以及後面一直等不到 `HIT` 的 `MISS`，各自都有好幾種原因。設定 `debug_header=True` 時，這類回應還會帶有 `X-Cache-Reason`：

| `X-Cache-Reason` | 伴隨 | 原因 |
|------------------|------|------|
| `no-store` | `BYPASS` | 路由設定了 `no_store`。 |
| `private` | `BYPASS` | 路由設定了 `private`。 |
| `no-ttl` | `BYPASS` | 路由沒有 `ttl`，或 `ttl=0`。 |
| `authorization`、`session`、`credential` | `BYPASS` | 路由不讓它進入後端的[帶有憑證的請求](#requests-with-credentials)（`Authorization` 標頭、session 資料，或路由的依賴項讀取的 API 金鑰或 Cookie）。 |
| `request-no-store` | `BYPASS` | 請求的 `Cache-Control` 如此要求，且路由設定了 `client_cache_control`。 |
| `disabled` | `BYPASS` | 整個行程的快取已[關閉](TESTING.md#switching-off)。 |
| `status` | `MISS`、`REFRESH` | handler 回應的不是 2xx（或是 206）。 |
| `streamed` | `MISS`、`REFRESH` | `StreamingResponse` 或 `FileResponse`：沒有可儲存的內容。 |
| `set-cookie` | `MISS`、`REFRESH` | handler 或某個依賴項設定了 cookie 或寫入了 `request.session`（session 中介軟體在 `@cache` 之後才加上它的 cookie；不記錄寫入的 session，若不是空的，或由 starsessions 載入時有資料而後被清空，視為已寫入）：儲存的副本會把某位訪客的 cookie 或 session 資料交給下一位。回應會以 `private` 送出。其他之後才由中介軟體加上的 cookie 在這裡看不到。 |
| `vary` | `MISS`、`REFRESH` | handler 或某個依賴項設定了 `Vary: *`，或在使用預設鍵時，設定的 `Vary` 列出了路由 `vary` 以外的標頭：儲存的副本會不論該標頭的值都被送出。每個路由與標頭只會以 `WARNING` 記錄一次。請把該標頭加入 `vary=`。 |
| `response-cache-control` | `MISS`、`REFRESH` | handler 或某個依賴項在這個回應送出了 `Cache-Control: private` 或 `no-store`。 |
| `dependency-status` | `MISS`、`REFRESH` | 某個依賴項設定了狀態碼，它可能只對這個請求成立。 |
| `head` | `MISS`、`REFRESH` | handler 為 `HEAD` 請求執行了；只有 `GET` 的回應會被儲存。 |
| `tag-read-failed`、`tag-invalidated` | `MISS`、`REFRESH` | [有 tag](#by-tag) 的路由，其 tag 版本讀取失敗，或在 handler 執行期間改變：儲存這個回應可能留下一個失效操作沒有涵蓋到的項目。 |
| `write-failed` | `MISS`、`REFRESH` | 後端拒絕寫入或無法連線，而路由為 `fail_open=True`。 |
| `read-failed` | `MISS` | 無法讀取後端（且為 `fail_open=True`），因此不嘗試寫入：寫入多半也會失敗，而且要等它自己的逾時。0.6.3 之前仍會嘗試，因此中斷期間每個請求都要等兩次逾時。使用 `coalesce` 時，也用於直接拿到同時進行之請求回應的請求。 |

沒有這個標頭的回應，就是照常使用了快取。handler 以拋出例外代替回傳回應時也沒有原因：它的事件是不帶 `reason` 的 `miss` 或 `bypass`。同一個值也會出現在該請求[事件](#counting-hits-and-misses)的 `reason` 上，型別為 `fastapi_cachex.CacheReason`。這些值屬於公開 API，所以可以當作指標的 label：只有在破壞性變更時才會改名或移除。

### 帶有憑證的請求 {#requests-with-credentials}

請求具備以下任一項，就算是帶有憑證：

- `Authorization` 標頭；
- 不是空的 `request.session` 資料，來自任何 Session 中介軟體；
- 路由的依賴項用來辨識呼叫者的 API 金鑰或 Cookie：FastAPI 的 `APIKeyHeader` 或 `APIKeyCookie`，或 `Cookie()` 參數，位於依賴樹的任何一層，且請求有送出它（若 `Cookie()` 模型能讀到自己沒有宣告的 Cookie，則是任何 Cookie：設定 `extra="allow"`、有 `mode="before"` 或 `"wrap"` 的模型驗證器、自訂 `__init__`、是 `RootModel`，或參數本身帶有 `BeforeValidator` 之類的驗證器）。放在查詢字串的 API 金鑰（`APIKeyQuery`）本來就是鍵的一部分，路由沒有讀取的 Cookie 也不算。只是偏好設定的 Cookie（`theme: Cookie()`）同樣算數；若回應對每位使用者都相同，這類路由可以設定 `public=True`，並在 `vary` 中以正規化函式列出該 Cookie，以保留快取命中（`public` 也會讓帶有 `Authorization` 的請求共用回應，並送出 `Cache-Control: public`）；否則請設定 `cache_authorized=True`，並使用把使用者與偏好設定都放進鍵中的 `key_builder`。

這類請求只有在路由設定 `public=True`，或設定 `cache_authorized=True` **而且**鍵能區分呼叫者時，才會讀寫後端：設定了 `key_builder`，或 `vary` 列出攜帶該憑證的標頭（`Authorization`；Session 資料與 Cookie 為 `Cookie`；或 API 金鑰的標頭），而且不帶正規化函式，因為正規化函式可能把每位呼叫者都對應到同一個值。API 金鑰標頭只有在 `vary` 會雜湊它時才算數（名稱含有 `key`、`token`、`secret`、`auth`、`session` 或 `password`，見[憑證標頭會雜湊](#credential-headers-are-hashed)）；名稱不是這樣的標頭（例如 `X-Client`），請改用會雜湊它的 `key_builder`。請求帶有的每一項憑證都必須這樣放進鍵中：所有呼叫者共用的 `Authorization` 閘道權杖，無法說明 Session 屬於誰。否則它會繞過後端並以 `private` 回應，因此一位呼叫者的回應絕不會提供給另一位。0.6.3 之前，API 金鑰與 Cookie 不算憑證，而 `cache_authorized=True` 搭配預設鍵時，所有呼叫者會共用同一筆項目（#574）。

因此，每個請求都送出 `Authorization` 的單頁應用程式，或每位訪客都有 Session 資料的網站，在只加上 `@cache` 的路由上完全不會命中快取。請依 handler 回傳的內容選擇：

- **每位使用者得到相同的回應**（商品列表、公開文章）：設定 `public=True`。帶有 `Authorization` 或 Session 資料的請求就會像其他請求一樣讀寫後端。注意 `public=True` 也會把送往下游的標頭改為 `Cache-Control: public, ...`，告訴 CDN 或反向 proxy 即使請求帶有憑證也可以儲存這個回應。只有在這確實成立時才使用它。
- **回應依使用者而不同**（個人資料、購物車、儀表板）：設定 `cache_authorized=True`，並搭配把已驗證的呼叫者身分放進鍵的 `key_builder`（或在 `vary` 列出憑證所在的標頭），讓每位使用者擁有自己的項目（見[需驗證身分的端點](#authenticated-endpoints)）。使用預設鍵且沒有這樣的 `vary` 時，`cache_authorized=True` 仍會繞過後端。回應仍以 `private` 送出，因此下游只有使用者自己的瀏覽器會保留一份。若不需要伺服器端快取，兩個選項都不要設定（或使用 `private=True`），只讓瀏覽器快取它。
- **通過檢查的每位呼叫者得到相同的回應，而且不能讓下游的共用快取儲存**（例如以 API 金鑰保護的內容）：設定 `cache_authorized=True, key_builder=default_key_builder`。刻意傳入預設的 key builder，就會讓他們共用同一筆項目，而回應仍以 `private` 送出。

為了不讓 0% 的命中率無人察覺，路由第一次因憑證而繞過後端時，會在 `fastapi_cachex.cache` logger 上以 `WARNING` 等級記錄一次，內容包含路由樣板（例如 `'/items/{item_id}'`）、造成繞過的憑證（`Authorization` 標頭、不是空的 `request.session` 資料，或以名稱指出的 API 金鑰標頭或 Cookie），以及上述選項：

```text
@cache bypassed the shared backend for route '/products': the request carried an Authorization header, so the response is not cached and is sent with Cache-Control: private. If the response is the same for every user, set @cache(public=True) (this also sends Cache-Control: public, so shared caches downstream may store it). If it is per user, put the verified caller's identity into the key with a key_builder (or list the header that carries it in vary) and set cache_authorized=True. Logged once per route and credential; each bypass is logged at DEBUG.
```

在鍵無法辨識呼叫者的 `cache_authorized=True` 路由上，訊息會改為說明這一點：

```text
@cache bypassed the shared backend for route '/me': the request carried an Authorization header and the route sets cache_authorized=True, but the cache key does not identify the caller, so the response is not cached (it would be served to the next caller) and is sent with Cache-Control: private. Put the verified caller's identity (for a session, the user ID it holds) into the key with a key_builder, or, if a header carries it, list that header in vary. To share one entry between all callers on purpose, pass key_builder=default_key_builder, or set public=True. Logged once per route and credential; each bypass is logged at DEBUG.
```

這個警告在行程的生命週期內，每個路由與憑證種類只記錄一次（因此每個 worker 一次），而且絕不包含標頭值或權杖。每次繞過仍會以 `DEBUG` 等級記錄。若繞過正是你要的，請在路由上設定 `private=True`，它會繞過後端而不發出警告；或是提高 logger 的等級：

```python
import logging

logging.getLogger("fastapi_cachex.cache").setLevel(logging.ERROR)
```

這也會隱藏下文所述的後端錯誤警告，因此適用時請優先使用 `private=True`。

### 不在鍵中的輸入 {#unkeyed-inputs}

其他輸入不會繞過後端，因為回應不一定取決於它們。使用預設鍵時，這些輸入不同的呼叫者會共用同一筆項目。這類路由第一次有請求讀取後端時，會以 `WARNING` 等級記錄，每個路由與輸入一次，對象包括：

- 在依賴樹的任何一層以 `Header()` 讀取、但不在 `vary` 中的標頭，包括 `Header()` 模型的欄位。不包括 `Host`（鍵的一部分）、`Authorization`（除非路由另有設定，否則會繞過後端）、`Cache-Control`、`If-None-Match`、`If-Modified-Since`、`Range` 與 `If-Range`；
- 在會回應 GET 的路由上宣告的本文參數；
- `request.user`：Starlette 的 `AuthenticationMiddleware` 驗證了某位呼叫者之後，除非 `vary` 列出該請求送出的[憑證標頭](#credential-headers-are-hashed)，且沒有為它設定正規化函式。

```text
@cache keeps one entry of route '/greeting' for requests that differ in the accept-language header (read with Header()): the cache key does not hold it. If the response depends on it, one caller's response is served to the next: put it into the key (a header with @cache(vary=...), anything else with a key_builder), or set private=True. If it does not, key_builder=default_key_builder silences this, but not on a cache_authorized=True route, where that shares one entry between all callers. Logged once per route and input.
```

這只是警告：儲存與送出的內容都不變，也絕不會記錄任何值。`public=True` 表示不論由誰請求，回應都相同，因此它會讓 `request.user` 與名稱像憑證的標頭（`X-API-Key`）不再發出警告，但 `Accept-Language` 或本文仍會。從不提供已儲存項目的路由（`private`、`no_store`、`no_cache`、沒有正數 `ttl`），以及設定了 `key_builder` 的路由，都不會檢查。

若回應並不取決於該輸入（例如只用來記錄的請求 ID），請傳入 `key_builder=default_key_builder`：鍵維持不變。使用 `sort_query=False` 時，請改為傳入 `key_builder=lambda request: build_cache_key(request, sort_query=False)`。不要在 `cache_authorized=True` 的路由上這樣做，因為在那裡 `key_builder` 會被視為能區分呼叫者。

以其他方式讀取的輸入不會被發現：在 handler 中使用 `request.headers`、`request.cookies` 或 `await request.body()`，或由你的中介軟體放進 `request.state` 的值。

### 後端發生錯誤時 {#when-the-backend-fails}

`@cache` 採取 fail open。讀取時後端拋出錯誤（例如 Redis 或 Memcached 無法連線），該請求會被當成快取未命中，照常執行 handler。儲存回應時拋出錯誤（例如回應超過 Memcached 的項目大小上限，預設為 1 MB），回應會照常送出，只是不會被儲存。兩種情況都會在 `fastapi_cachex.cache` logger 記錄一則警告，因此後端中斷不會讓有快取的路由變成 500；負載會轉到你的 handler 上，請留意這些警告。每一種失敗（讀取失敗、寫入失敗……）每分鐘最多以 `WARNING` 記錄一次，並附上自上次警告以來的失敗次數（因此一波失敗的次數會在下一次同類失敗時才出現）；每次失敗都會以 `DEBUG` 記錄，並回報為 [`error` 事件](#counting-hits-and-misses)。0.6.3 之前每個失敗的請求都會各自記錄一則警告，因此中斷期間日誌會被大量洗版。

fail open 的速度取決於後端多快回報錯誤。redis-py 8 預設會以指數退避重試失敗的 Redis 指令 10 次，因此在 Redis 拒絕連線時，一次讀取要約 3 到 4 秒才會失敗；快取請求只需付出一次，因為讀取失敗後不會再寫入。若 Redis 主機完全沒有回應，每次嘗試還得等到連線逾時，一個請求可能需要約 15 秒。redis-py 7.x 會重試 3 次，每次之間最多等待 10 秒，每個請求約 7 秒。若要在逾時設定內就失敗，可透過後端的關鍵字引數關閉重試並縮短逾時：

```python
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from fastapi_cachex import BackendProxy
from fastapi_cachex.backends import AsyncRedisCacheBackend

backend = AsyncRedisCacheBackend(
    host="127.0.0.1",
    port=6379,
    retry=Retry(NoBackoff(), 0),  # 不重試：第一次錯誤就是最終結果
    socket_connect_timeout=0.25,  # 建立連線的秒數上限
    socket_timeout=0.5,  # 等待回覆的秒數上限
)
BackendProxy.set(backend)
```

取捨請見[Redis 停止運作時快速失敗](BACKENDS.md#failing-fast-when-redis-is-down)。

警告會列出請求的 method、路徑與 `key_ref`（快取鍵的簡短摘要），但不會列出快取鍵本身：快取鍵含有原始查詢字串、`vary` 標頭值以及任何 `build_cache_key` 元件，可能是 token 或個人資料。完整的快取鍵會以 `DEBUG` 等級連同相同的 `key_ref` 記錄，因此排查問題時在 `fastapi_cachex.cache` 開啟 `DEBUG`，即可將警告對應到其快取鍵。

`key_ref` 是以每個行程自行產生的隨機金鑰計算的 HMAC-SHA256，因此無法靠雜湊猜測值，從日誌還原形狀可猜的鍵（`user:83117`）。同一個快取鍵在一個行程內的 `key_ref` 都相同，但在另一個 worker 或重新啟動之後就不同（從已匯入本套件的行程 fork 出來的 worker 則會共用），也無法由快取鍵自行算出。請以同一個行程的 `DEBUG` 記錄對應警告。0.7.4 以前它是一般的 SHA-256，在任何地方都相同（#638）。`CacheManager`、`CacheLock` 與 Memcached 後端的訊息使用相同的 `key_ref`。無論是哪一種訊息，`fastapi_cachex.types` logger 都會以 `DEBUG` 記錄 `key_ref` 與對應的快取鍵。

傳入 `fail_open=False` 則會讓後端錯誤直接往外拋出，使該請求失敗：

```python
@app.get("/report")
@cache(ttl=300, fail_open=False)
async def report():
    return await build_report()
```

這只適用於 `@cache`。`invalidate()`、`CacheManager` 與 `CacheLock` 仍會把後端錯誤拋給呼叫端。

#### 中斷期間的警告 {#log-throttling}

其他在某個東西中斷期間會不斷重複的警告，也遵循上述後端失敗的規則：每個行程每分鐘最多一次，其餘以 `DEBUG` 記錄，並計入下一則警告。0.7.5 之前每次都會記錄，有些還附上 traceback。

- 在 `fastapi_cachex.cache` 上，每個 handler 與其宣告的路徑各自每分鐘最多一次（以多個前綴引入的同一個 router 可能只算一個）：handler 失敗或回應 5xx 而改以[過期項目](#serving-stale-responses)回應、更新失敗或更新的回應沒有被儲存，以及等待其他 worker 過久。handler 以另一種方式失敗（不同的例外型別）時會立即記錄。整個行程合計每分鐘最多一次：[`coalesce="distributed"`](#concurrent-misses) 的鎖無法釋放。
- 在 `fastapi_cachex.manager` 上：過期值更新失敗（每種例外型別各自每分鐘最多一次）、cache stampede 保護的鎖無法釋放，以及 `wait_timeout` 用盡。
- 在 `fastapi_cachex.lock` 上：鎖的續約失敗，或撤回佔用失敗（[分散式鎖](LOCK.md)）。

## 快取鍵 {#cache-keys}

快取鍵以下列格式產生，以避免衝突：

```
http:v3|{scheme}|{method}|{host}|{path}|{query_params}
```

`http:v3` 是格式標籤（`CacheKey.FORMAT_TAG`）。之後的鍵格式會使用另一個標籤，因此其鍵不會與這些鍵衝突；在 Redis 與記憶體後端上，`clear_pattern("http:v3|*")` 會移除這個格式的所有 HTTP 快取項目。

這可確保：

- http 與 https 使用各自的項目，因此以請求 URL 建立絕對連結的回應，會保有它建立時的 scheme（0.7.0 起，見[遷移至 0.7.0](MIGRATING_0_7.md#key-scheme)）。scheme 是應用程式看到的值：在終止 TLS 的代理之後，除非伺服器套用代理的 `X-Forwarded-Proto`，否則它是 `http`。
- 方法是快取鍵的一部分
- 不同的主機不共用快取（適用於多租戶情境）
- 不同的查詢參數各有獨立的快取項目
- 同一個端點搭配不同參數時可以各自快取

查詢參數會先依名稱排序，再建立快取鍵，因此 `?a=1&b=2` 與 `?b=2&a=1` 共用同一筆項目。排序是穩定的：同名參數的多個值保留用戶端送出的順序，因為以 `tag: list[str]` 讀取的 handler 看到的正是這個順序，所以 `?tag=b&tag=a` 與 `?tag=a&tag=b` 仍是兩筆項目。名稱以解碼後的值比較（`%61` 視為 `a` 排序，快取鍵本來就這樣寫它），每個名稱與值的編碼都與未排序的快取鍵完全相同，只有順序改變：已經依序排列的查詢，不論是否排序都得到相同的鍵。快取鍵原本就視為相同的仍然相同（`?a` 與 `?a=`、`&&` 產生的空段），其餘一律不會合併。0.4.0 起預設會排序（[#72](https://github.com/allen0099/FastAPI-CacheX/issues/72)，見[遷移至 0.4.0](MIGRATING_0_4.md#cache-keys)）。

回應取決於用戶端送出之查詢順序的 handler（例如從 `request.url` 複製的自身連結或分頁連結）應關閉排序，否則第一位呼叫者的順序會被快取，並提供給送出其他順序的呼叫者：

```python
@app.get("/search")
@cache(ttl=60, sort_query=False)
async def search(request: Request, q: str, limit: int = 10):
    return {"self": str(request.url), "items": await run_search(q, limit)}
```

對這樣的路由呼叫 `invalidate()` 時也要傳入 `sort_query=False`（見[使單一快取路由失效](#invalidating-a-single-cached-route)）。

`sort_query` 只套用於預設的 key builder。`build_cache_key()` 也會排序，因此呼叫它的自訂 `key_builder` 不需指定就會排序；在 `@cache` 中同時傳入 `sort_query` 與自訂的 `key_builder`，套用裝飾器時就會拋出 `CacheXError`。若要保留送出的順序，請在 builder 中呼叫 `build_cache_key(request, ..., sort_query=False)`。

在鍵中編碼後超過 200 位元組的查詢字串，會改以 `sha256:` 加上 64 個十六進位字元的摘要儲存，因此用戶端無法讓鍵中查詢的部分無限變長。（超過 250 位元組的整個鍵，含前綴，Memcached 仍會整個雜湊；略低於門檻的查詢配上較長的 host 或路徑仍可能超過。）摘要在排序之後計算，因此順序不同的長查詢仍共用同一筆項目。路徑維持可讀，所以 `clear_path()` 仍找得到該項目（需帶上 `include_params=True`，因為查詢不是空的），監控路由則以 `query_params` 顯示這個摘要。用戶端送出的查詢不可能看起來像摘要：鍵中的 `:` 會寫成 `%3A`。

host 與路徑來自用戶端，因此其中的 `|` 與 `%` 會以百分比編碼寫入（`%7C` 與 `%25`）。含有 `|` 的 `Host` 標頭或路徑因此無法讓各段錯位，使某個請求的快取鍵與另一個請求相同。路徑取的是路由比對用的解碼後路徑（`request.scope["path"]`），因此 handler 區分開的兩個路徑不會共用快取鍵；不能用 `request.url.path`，因為它把字面上的 `%23` 與 `#` 寫成同樣的字串，還會刪掉 TAB、CR 與 LF（[#637](https://github.com/allen0099/FastAPI-CacheX/issues/637)）。查詢字串本來就經過 URL 編碼。`clear_path()` 接受應用程式看到的解碼後路徑，並以同樣方式編碼（`request.url.path` 為 `?`、`#`、`\` 寫出的 `%3F`、`%23`、`%5C`，同時比對這些字元與字面上的寫法）；`clear_pattern()` 比對的是儲存的快取鍵，所以在模式中要把 `|` 寫成 `%7C`。0.4.0 完全不讀取 0.3.x 寫入的項目，它們會重新快取一次（見[遷移至 0.4.0](MIGRATING_0_4.md#cache-keys)）。

host 會先經過正規化，讓同一個來源的各種寫法共用同一筆項目：轉為小寫（主機名稱不分大小寫），並去除空的連接埠或該 scheme 的預設連接埠（http 為 `:80`，https 為 `:443`）。在 http 上，`Example.com`、`example.com:80` 與 `example.com` 是同一個鍵 `example.com`；`example.com:8080` 保留連接埠，IPv6 位址則保留方括號（`[::1]:8000`）。scheme 以應用程式看到的為準：在終止 TLS 的代理之後，除非套用了代理的標頭（uvicorn 會套用 `--forwarded-allow-ips` 中位址送來的標頭），否則 scheme 是 `http`，因此這類代理送來的 `Host: example.com:443` 會保留連接埠。沒有 `Host` 標頭的請求使用 `unknown`。

除此之外，host 仍是用戶端送來的任何值。除非應用程式前方的反向代理或負載平衡器已會拒絕未知的 host，否則請加上 Starlette 的 `TrustedHostMiddleware`，讓偽造的 `Host` 得到 `400`，而不是在快取中塞滿沒有其他人會請求的項目：

```python
from starlette.middleware.trustedhost import TrustedHostMiddleware

app.add_middleware(
    TrustedHostMiddleware, allowed_hosts=["example.com", "*.example.com"]
)
```

### 用戶端變換的查詢字串 {#varying-query-strings}

快取鍵包含整個查詢字串，因此每個不同的查詢字串都會有自己的項目，它的第一個請求也會執行 handler。FastAPI 會忽略路由沒有宣告的參數，所以送出 `?_=<亂數>` 的用戶端每次請求都會產生新項目，回應卻完全相同；已宣告參數的自由文字或沒有上限的值（`?q=...`、`?page=...`）也一樣，路徑參數的不同寫法也是：`/items/4`、`/items/04` 與 `/items/004` 送到 `item_id: int` 的 handler 時沒有差別，卻是三筆項目。用戶端因此能以它送出請求的速度撐大快取。

把參數排除在快取鍵之外只能擋下未宣告的參數，擋不住 `?q=`、`?page=`，還會帶來另一種風險：如果回應會反射被排除的參數（例如以 `request.url` 組出的連結），它會存在不帶那個參數的請求的快取鍵下，提供給所有用戶端（快取投毒）。請改為限制快取的容量：

- `MemoryBackend(max_entries=...)` 會淘汰最久未使用的項目（[記憶體](BACKENDS.md#in-memory-default)）。
- Redis 需要設定 `maxmemory` 與會淘汰的策略，否則會一直成長到伺服器用盡記憶體（[限制 Redis 的記憶體](BACKENDS.md#redis-memory)）。
- Memcached 受記憶體上限限制，會自行淘汰（[Memcached](BACKENDS.md#memcached)）。
- 在應用程式前方限流（反向 proxy、API gateway），限制單一用戶端新增項目的速度。

有了容量限制，用戶端最多只能把有用的項目擠出去，降低命中率；它的每個請求對 handler 造成的負擔，與沒有快取的路由相同。

### 在鍵中加入其他段 {#adding-components-to-the-key}

需要多一個維度（使用者 ID、租戶、語系）的自訂 `key_builder`，應呼叫 `build_cache_key(request, *components)`，而不是自行重組格式。不傳入任何段時，它回傳的正是預設的鍵；每個段會附加在查詢字串之後：

```
http:v3|{scheme}|{method}|{host}|{path}|{query_params}|{component}|...
```

```python
from fastapi import Request

from fastapi_cachex import build_cache_key


def per_tenant_key(request: Request) -> str:
    return build_cache_key(request, request.state.tenant_id)
```

段必須是 `str` 或 `int`（`int` 以十進位寫入，因此 `1` 與 `"1"` 是同一個段）；其他型別，包括 `None`，都會引發 `TypeError`，避免缺少的 ID 悄悄讓所有這類呼叫者共用同一個 `"None"` 鍵。每個段都與 host 和路徑一樣以百分比編碼，因此含有 `|` 的值無法讓各段錯位。空字串仍是一個段：`build_cache_key(request, "")` 不等於預設的鍵。

由於路徑仍在原本的位置，`clear_path()` 依然找得到這些鍵：不帶 `include_params` 時，會清除該路徑下查詢字串為空的所有項目，不論其他段為何；帶上它則清除該路徑的所有項目。監控路由會把其他段解碼後列在 `extra_components` 中。`default_key_builder(request)` 就是 `build_cache_key(request)`。

`CacheKey` 則是以值的形式表示同一個鍵。`CacheKey.from_request(request, *components)` 建立它，`to_str()` 得到與 `build_cache_key` 相同的字串，`CacheKey.parse(key)` 則把已儲存的鍵解碼為 `scheme`、`method`、`host`、`path`、`query` 與 `extra`；若不是 HTTP 鍵（例如 `CacheManager` 的鍵，或沒有 `http:v3` 格式標籤的鍵），則回傳 `None`：

```python
from fastapi_cachex import CacheKey

for key in await backend.get_all_keys():
    parsed = CacheKey.parse(key)
    if parsed is not None and parsed.path.startswith("/reports/"):
        print(parsed.host, parsed.query, parsed.extra)
```

Redis 與 Memcached 後端還會在每個鍵前面加上自己的前綴（預設為 `fastapi_cachex:`），讓其他應用程式可以共用同一台伺服器；`MemoryBackend` 沒有前綴。`CacheManager`（見[應用層快取](APP_CACHE.md)）則使用另一個較簡單、以 `cache:` 為前綴的鍵命名空間，而不是這種以 `|` 分隔的格式，因為它的鍵與 HTTP 請求無關。

回傳自行組成、而非由 `build_cache_key()`（或 `CacheKey`）建立之鍵的 `key_builder`，仍可以快取、以 `invalidate()` 使項目失效，也能以 `clear_pattern()` 清除。但這種鍵沒有 `http:v3` 格式標籤，因此 `clear_path()` 找不到它，監控路由也會略過它。

### 多個租戶 {#tenants}

各自有主機名稱的租戶（`acme.example.com`）本來就有各自的項目，因為主機是快取鍵的一部分。如果租戶來自別處，例如權杖的 claim 或標頭，請把它放進快取鍵，並以它標記項目，這樣就能只讓單一租戶的項目失效：

```python
from fastapi import FastAPI, Request

from fastapi_cachex import build_cache_key, cache, invalidate_tags

app = FastAPI()


def per_tenant_key(request: Request) -> str:
    # 由你的身分驗證 middleware 依驗證過的權杖設定。
    return build_cache_key(request, request.state.tenant_id)


@app.get("/products")
@cache(
    ttl=300,
    key_builder=per_tenant_key,
    cache_authorized=True,
    tags=lambda request: [f"tenant:{request.state.tenant_id}"],
)
async def list_products(request: Request):
    return await load_products(request.state.tenant_id)


async def forget_tenant(tenant_id: str) -> None:
    await invalidate_tags(f"tenant:{tenant_id}")
```

同一個租戶的所有人共用這個項目，因此回應不能因使用者或使用者的檢視權限而異。租戶必須來自驗證過的來源：若取自用戶端能自行決定的標頭，用戶端就能讀到其他租戶的項目。`key_prefix` 無法用來區分租戶，因為一個後端只有一個前綴。租戶若來自標頭，也請把該標頭加入 `vary`，CDN 或瀏覽器才會分開保存。

### 依請求標頭區分 {#varying-on-request-headers}

快取鍵不包含任何請求標頭，因此回應內容取決於 `Accept-Language` 等標頭的路由，會把第一個快取下來的語言提供給所有人。請把這類標頭列在 `vary` 中：

```python
@app.get("/greeting")
@cache(ttl=300, vary=["Accept-Language"])
async def greeting(request: Request):
    return {"text": translate("hello", request.headers.get("accept-language"))}
```

每個列出的標頭都會在鍵中加入一個 `name=value` 段：名稱轉為小寫，值去除前後空白（重複的標頭行以 `,` 串接），缺少的標頭視同空值。這些段與鍵的其他部分一樣經過編碼，並接在 `key_builder` 回傳的鍵之後，因此 `vary` 可以與自訂的 key builder 一起使用：`key_builder` 回傳 `build_cache_key(request, "tenant-1")` 時，鍵為 `http:v3|https|GET|example.com|/greeting||tenant-1|accept-language=de`。沒有設定 `vary` 的路由，鍵維持不變。

這些名稱也會加入該路由對 GET 或 HEAD 請求的每個回應的 `Vary` 標頭，不論是 200 或 304，也不論是否由後端提供（`private`、`no_store`、繞過後端的 `Authorization` 請求，或未儲存的回應），讓應用程式前方的共用快取也依它們區分。回應已列出的名稱（不分大小寫）不會重複加入，帶有 `Vary: *` 的回應則維持原樣。

`vary` 必須是由標頭欄位名稱組成的 list（或 tuple），或是「名稱 → [正規化函式](#vary-normaliser)」的 mapping。套用裝飾器時，會拒絕 `vary="Accept"` 這類單一字串，以及空名稱、`*` 與任何不是有效欄位名稱的值。

#### 正規化標頭的值 {#vary-normaliser}

標頭的值來自用戶端，因此每個不同的值都是一筆獨立的項目：即使路由只提供 `en` 與 `zh-TW`，`Accept-Language: en-US,en;q=0.9` 與 `Accept-Language: en` 仍會存成兩筆。若要只依路由實際區分的值來建立鍵，請給 `vary` 一個「標頭名稱 → 函式」的 mapping：

```python
def locale(value: str) -> str:
    return "zh-TW" if value.lower().startswith("zh") else "en"


@app.get("/greeting")
@cache(ttl=300, vary={"Accept-Language": locale})
async def greeting(request: Request):
    return {
        "text": translate("hello", locale(request.headers.get("accept-language", "")))
    }
```

- 函式會收到如上所述的標頭值（已去除前後空白、重複的行已合併，標頭不存在時為 `""`），並回傳要放進鍵裡的 `str` 或 `int`：`accept-language=en`。回傳其他型別會拋出 `CacheXError`。
- 對應到 `None` 的名稱會以它自己的值作為鍵，和清單形式完全相同，因此 `vary={"Accept-Language": locale, "Origin": None}` 可以混用兩者。
- `Vary` 回應標頭仍然列出該標頭。應用程式前方的快取無法執行你的函式，所以它仍會為每個原始值各保留一份；這個上限只適用於本函式庫的後端。
- `invalidate()` 與 `invalidate_path()` 接受相同的 mapping，並建立相同的鍵元件。對使用正規化函式的路由傳入清單形式，會組出另一個鍵，什麼也不會刪除。
- 函式必須是一般的 `def`（`async def` 會在套用裝飾器時被拒絕）。每個會查詢快取的 GET 或 HEAD 請求都會執行它一次，而且在讀取後端之前，所以請保持輕量；其他方法或略過快取的請求不會呼叫它。它是你的程式碼：它拋出的例外會讓請求失敗，不在 `fail_open` 的範圍內。
- 若要為它加上型別註記，請從 `fastapi_cachex` 匯入 `VaryNormaliser`（`Callable[[str], str | int]`）。
- 憑證標頭經正規化後的值仍然會被[雜湊](#credential-headers-are-hashed)，而帶有正規化函式的 `Cookie` 不會發出該節所述的警告。

#### 憑證標頭會雜湊 {#credential-headers-are-hashed}

快取鍵並非機密：`get_all_keys()` 會列出它、`/cached-records` 與 `/cached-hits` 監控路由會顯示它，Redis 或 Memcached 的鍵空間也會原樣儲存它。因此對於攜帶憑證的標頭，也就是 `Authorization`、`Proxy-Authorization`、`Cookie` 與 `X-Session-Token`（0.5.0 移除的 Session 中介軟體所用的權杖標頭），不分大小寫，該段存放的是值（依上述方式去除空白並串接）的完整十六進位 SHA-256，而不是值本身：

```
http:v3|https|GET|example.com|/me||authorization=sha256:3f0a…（64 個十六進位字元）
```

同一個權杖永遠得到同一個摘要，因此會命中自己的項目；兩個不同的權杖則得到兩筆項目。摘要能讓隨手查看鍵的人看不到權杖，但它並非機密：它只是一般的 SHA-256，能讀取鍵的人可以拿猜測值逐一比對，還原較短的 API 金鑰 或強度不足的 Basic 密碼，而且同一個權杖在每個應用程式中都得到相同的摘要。請把讀取鍵的權限（監控路由、伺服器的鍵空間、`DEBUG` 記錄）視同讀取憑證雜湊值的權限，或[以密鑰計算摘要](#vary-secret)。缺少或空白的憑證標頭不會雜湊，而是與其他空標頭一樣維持 `authorization=`，讓所有匿名呼叫者共用一筆項目，鍵也仍看得出這是匿名的那一筆。名稱含有 `key`、`token`、`secret`、`auth`、`session` 或 `password`（不分大小寫）的其他標頭，例如 `X-API-Key` 或 `X-Auth-Token`，也會以相同方式雜湊：`cache_authorized` 路由正是靠列出攜帶 API 金鑰的標頭，以它作為鍵（見[帶有憑證的請求](#requests-with-credentials)）。0.6.3 之前這些標頭維持可讀，因此 API 金鑰本身會出現在鍵中（#575）。其他標頭都維持可讀；若你的標頭以其他名稱帶有機密，請透過 `key_builder`（自行雜湊）而不是 `vary` 以它作為鍵。

單獨使用 `vary=["Authorization"]` 不會解除針對已授權請求的規則（見[帶有憑證的請求](#requests-with-credentials)）：除非路由設定 `public=True` 或同時傳入 `cache_authorized=True`，帶有 `Authorization` 標頭的請求仍會繞過後端。兩者都沒有設定時，只會儲存匿名的 `authorization=` 那一筆。設定 `cache_authorized=True` 時，正是 `vary=["Authorization"]` 辨識呼叫者，因此每個權杖會有自己的項目。

#### 以密鑰計算摘要 {#vary-secret}

設定密鑰之後，這些摘要會改為以它計算的 HMAC-SHA256。能讀取鍵但沒有密鑰的人，就無法再拿猜測值逐一比對，也無法認出同一個權杖在另一個使用不同密鑰的應用程式中的摘要：

```bash
openssl rand -hex 32  # 只產生一次；與應用程式的其他密鑰放在一起
```

```python
from fastapi_cachex import set_vary_secret

set_vary_secret(settings.vary_secret)  # 在啟動時設定，例如在 lifespan 中
```

或者不改程式碼，以 `FASTAPI_CACHEX_VARY_SECRET=<密鑰>` 啟動每個行程（只在匯入 `fastapi_cachex` 時讀取一次）。鍵中會標明是哪一種摘要：

```
http:v3|https|GET|example.com|/me||authorization=hmac-sha256:9c41…（64 個十六進位字元）
```

- 預設不啟用：沒有設定密鑰時，鍵就是上述的 `sha256:` 形式。只有 `vary` 的憑證標頭會改變，其他鍵都維持原樣。
- **每個行程都必須使用相同的密鑰**，重新啟動之後也一樣：每個 worker，以及每個以 `vary` 呼叫 `invalidate()` 或 `invalidate_path()` 的腳本或工作。密鑰不同或沒有設定的行程會組出不同的鍵：它讀不到其他行程的項目，它的 `invalidate()` 也刪不到那些項目。因此請不要在啟動時才產生密鑰。
- **設定、更換或移除密鑰，會讓這些項目未命中一次。** 舊的項目不會再被讀取，但會連同一般的摘要留在後端，直到過期；`clear_pattern("http:v3|*")`（Memcached 除外）可以立刻移除它們，但也會移除其他所有 HTTP 項目。滾動部署期間，若部分 worker 已使用新密鑰而部分尚未使用，`invalidate()` 只會刪到與自己同一種的項目；`clear_path()`（Memcached 除外）與 [tag](#by-tag) 則兩種都涵蓋。
- 密鑰必須是至少 32 位元組的字串。較短的密鑰會拋出 `ValueError`；若來自環境變數（包括空字串），則會讓匯入失敗，而不是改用一般的摘要繼續執行。呼叫者知道自己的權杖，因此密鑰太短時，同時看得到其摘要的人就可能猜出密鑰。前後的空白會被去除。
- 它無法防範也能讀取密鑰的人，例如能從應用程式的環境變數讀到它：對他們而言，這又只是一般的雜湊。摘要也仍然看得出哪些項目屬於同一個權杖。

#### `vary=["Cookie"]` 會發出警告 {#varycookie-warns}

列出 `Cookie` 會以整個 `Cookie` 標頭作為鍵，因此每位帶有不同 Cookie 組合（Session ID、分析用 ID、同意旗標）的訪客都會有自己的項目，而且任何 Cookie 改變時又會多出一筆：項目數量隨訪客人數增長。套用裝飾器時，`@cache` 會發出指向你 `@cache(...)` 那一行的 `UserWarning`。通常你真正需要的是下列其中之一：

- 讓 `key_builder` 回傳 `build_cache_key(request, <真正重要的那個 Cookie 或使用者 ID>)`，並自行在回應設定 `Vary: Cookie`；
- `private=True`，把每位訪客各自的回應交給瀏覽器快取。

針對單一呼叫者的規則仍然適用：帶有 Cookie 的請求會被快取，除非路由的依賴項讀取那個 Cookie（見[帶有憑證的請求](#requests-with-credentials)），但設定 Cookie 的回應一律不會儲存，並以 `private` 送出，因此每個請求都會更新 Session Cookie 的路由什麼也不會存。若你確實需要 `vary=["Cookie"]`，請在匯入定義該路由的模組之前，用標準的過濾器關閉這個警告：

```python
import warnings

warnings.filterwarnings("ignore", message="cache vary on Cookie")
```

`vary` 中的 `Authorization` 與 `X-Session-Token` 不會發出警告：它們同樣是每位呼叫者一筆項目，但這正是 `vary` 搭配 `cache_authorized=True` 的用途，而且呼叫者在多個請求間會沿用同一個權杖，不像任意組合的 Cookie。

> [!WARNING]
> **每個不同的標頭值都是一筆獨立的項目，而這些值來自用戶端。** `Accept-Language: de`、`de-DE`、`de-DE,de;q=0.9` 以及其他寫法都是不同的鍵，用戶端可以在每個請求送出新的值來塞滿後端。每多列一個標頭，項目數量就會成倍增加。若只有少數幾個值有意義，請改在 `key_builder` 中正規化，並自行把該標頭加入 `Vary`：
>
> ```python
> SUPPORTED = ("en", "de", "fr")
>
>
> def locale_key(request: Request) -> str:
>     wanted = request.headers.get("accept-language", "")
>     locale = next(
>         (tag for tag in SUPPORTED if wanted.lower().startswith(tag)), "en"
>     )
>     return build_cache_key(request, locale)
>
>
> @app.get("/greeting")
> @cache(ttl=300, key_builder=locale_key)
> async def greeting(request: Request, response: Response):
>     response.headers["Vary"] = "Accept-Language"
>     return {"text": translate("hello", locale_of(request))}
> ```

`clear_path()` 會清除某個路徑的所有變體（見[在鍵中加入其他段](#adding-components-to-the-key)）。`invalidate()` 接受同樣的 `vary` 清單，只會刪除傳入的請求所選中的那個變體。

### 需驗證身分的端點 {#authenticated-endpoints}

> [!WARNING]
> **預設的快取鍵不包含使用者身分。** 後端由所有 worker 與所有呼叫者共用，因此以預設的 key builder 快取需驗證身分的端點，會把某位使用者的回應提供給下一位存取相同路徑的使用者。
>
> 回應內容取決於請求者身分的端點，請擇一處理：
>
> 1. **`private=True`**：回應永遠不會從共用後端讀取，也不會寫入。`Cache-Control: private` 仍允許使用者自己的瀏覽器快取它，而 `If-None-Match` 重新驗證仍會對新產生的內容運作。
> 2. **包含呼叫者身分的 key builder**：確實需要依使用者區分的伺服器端快取時使用。不要設定 `private`：`private=True` 會繞過後端，key builder 就永遠不會被使用。呼叫者以 `Authorization` 標頭、Session 資料，或路由的依賴項讀取的 API 金鑰或 Cookie 驗證身分時，請傳入 `cache_authorized=True`：沒有它，這類請求同樣會繞過後端。
>
> `@cache` 能辨識的憑證列在[帶有憑證的請求](#requests-with-credentials)。它看不到的憑證，例如你的中介軟體不透過 `Cookie()` 參數或 `APIKeyCookie`、直接從 `request.cookies` 讀取的權杖 Cookie，或以 `Header()` 而不是 `APIKeyHeader` 讀取的權杖標頭，不會觸發繞過：只加上 `@cache` 會把第一位呼叫者的回應提供給所有人，請改用上面兩種做法之一。其中 `Header()` 參數與已驗證的 `request.user` 至少會記錄一次警告，見[不在鍵中的輸入](#unkeyed-inputs)。

```python
from fastapi import HTTPException
from fastapi import Request

from fastapi_cachex import build_cache_key
from fastapi_cachex import cache


# 1. 完全不放進共用快取。
@app.get("/me/profile")
@cache(ttl=60, private=True)
async def my_profile(user: CurrentUser):
    return user.profile


# 2. 或讓每位使用者擁有自己的項目。
def per_user_key(request: Request) -> str:
    # `request.state.user_id` 由你的驗證層在確認呼叫者身分後填入；
    # 絕對不要直接從未經驗證的請求標頭讀取身分（見下方說明）。
    user_id = getattr(request.state, "user_id", None)
    if user_id is None:
        # 拒絕請求：若改用 "anonymous" 之類的預設值，所有沒有 ID 的呼叫者
        # 會共用同一個項目，一位使用者的儀表板就會交給下一位。
        raise HTTPException(status_code=401)
    # 預設的鍵再加上使用者 ID，並與 host、路徑一樣經過編碼。
    return build_cache_key(request, user_id)


@app.get("/me/dashboard")
@cache(ttl=60, key_builder=per_user_key, cache_authorized=True)
async def my_dashboard(user: CurrentUser):
    # 對帶有 `Authorization` 或 Session 資料的請求，以
    # `Cache-Control: private, max-age=60` 送出：只有這個後端與
    # 使用者的瀏覽器會保留一份。
    return build_dashboard(user)
```

依使用者區分的項目只存在於你的後端。應用程式前方的共用快取（CDN、反向代理）只看得到 URL，因此即使設定了 `cache_authorized`，對帶有 `Authorization` 或 Session 資料的請求的每個回應仍帶有 `private`。若身分來自 `@cache` 看不到的 Cookie（由你的中介軟體直接讀取），沒有任何條件會把請求標記為帶有憑證，裝飾器的標頭會原樣送出：請設定 `private=True`（做法 1），或在共用快取可能儲存它時自行送出 `Vary: Cookie`。讀取 Session 的路由也一樣：Starlette 的 `SessionMiddleware` 只在 Session 被讀取過時才加上這個標頭（Starlette 1.0 之前則一律不加），而命中時不會執行讀取它的 handler。請在你自己的中介軟體中加上它：使用預設的快取鍵時，由 handler 設定這個標頭的回應不會被儲存。

> [!CAUTION]
> key builder 決定了誰能看到誰的資料，因此它讀取的身分必須來自已經驗證過的來源：已檢查權杖中的 claim、你的依賴項解析出的使用者，或驗證中介軟體寫入 `request.state` 的值。
>
> ```python
> # ❌ 絕對不要這樣做：任何人都能送出這個標頭。
> user_id = request.headers.get("x-user-id", "anonymous")
> ```
>
> 以原始請求標頭組成的鍵等同於水平權限提升：送出 `X-User-Id: <someone-else>` 就會拿到該使用者的快取回應。

> [!WARNING]
> 放進鍵的應該是 ID，而不是憑證本身。傳給 `build_cache_key` 的 Bearer 權杖、API 金鑰或 Session ID 會以可讀的形式存在鍵裡（只有分隔符號會被跳脫），任何能列出後端鍵的人（包括[監控路由](#monitoring-routes)）都看得到，`DEBUG` 日誌裡也會出現。請改用憑證所對應的使用者或租戶 ID，或它的帶金鑰摘要（`hmac.new(secret_bytes, token.encode(), "sha256").hexdigest()`）。

key builder 只在 `@cache` 讀取或寫入後端時執行，因此 `no_store=True`、`private=True`、沒有 `ttl` 的路由，以及繞過後端的[帶有憑證的請求](#requests-with-credentials)，都不會呼叫它。0.3.8 之前它仍會被呼叫，但只用於除錯日誌。請讓它不帶副作用。

key builder 必須是回傳 `str` 的同步函式，呼叫時不會被 await。`async def` 函式、具有 `async def __call__` 的物件，或包裝上述兩者的 `functools.partial`，都會在套用 `@cache` 時以 `CacheXError` 拒絕；`invalidate()` 也會在存取後端之前拒絕它們；[fastapi-cache2](MIGRATING_FROM_FASTAPI_CACHE2.md) 的 key builder（`func, namespace, request, ...`）也一樣。仍然回傳非 `str` 的 builder（例如回傳協程的同步包裝函式）會在請求時拋出 `CacheXError`。`fail_open` 不涵蓋這種情況：這是路由的錯誤，不是後端故障。需要非同步讀取的資料（例如從資料庫取得使用者），請在依賴項或中介軟體中讀取，放到 `request.state` 供 builder 使用。

## 清除快取 {#clearing-the-cache}

### 依路徑或模式 {#by-path-or-pattern}

清除用的方法位於後端上，可以透過 `CacheBackend` 依賴項注入，或以 `BackendProxy.get()` 取得。尚未設定後端時，`CacheBackend` 會註冊與 `@cache` 相同的 `MemoryBackend` 後備後端，因此在任何快取路由執行之前也能使用（0.3.8 之前在那之前會回應 `500`）；`BackendProxy.get()` 則仍會引發 `BackendNotFoundError`。

```python
from fastapi_cachex import CacheBackend


@app.post("/admin/clear")
async def clear(cache: CacheBackend) -> None:
    # 清除特定路徑：只清除「沒有」查詢參數的項目……
    await cache.clear_path("/api/users")
    # ……或連同所有查詢參數的變體一起清除
    await cache.clear_path("/api/users", include_params=True)

    # 依模式清除：比對整個鍵 http:v3|scheme|method|host|path|query
    await cache.clear_pattern("http:v3|*|GET|*|/api/users/*")
    # 你自己組成的鍵（例如 CacheManager 的鍵）可以直接比對
    await cache.clear_pattern("cache:user:*")

    # 清除全部
    await cache.clear()  # 移除所有快取項目
```

`clear_path()` 會比對該路徑在所有方法與主機下的項目。只寫成路徑的模式（例如 `clear_pattern("/api/users/*")`）無法比對到 HTTP 鍵；這類呼叫沒有清除任何項目時，會發出 `RuntimeWarning`，提示你改用 `clear_path()`。

Memcached 無法列舉鍵，因此 `clear_path()` 完全找不到 HTTP 項目：它只會刪除名稱與路徑完全相同的鍵，而且每次呼叫都會發出 `RuntimeWarning`。在 Memcached 上請改用下方的 `invalidate_path()`。

各後端支援的功能列於[後端](BACKENDS.md)。

### 依 tag {#by-tag}

當同一筆資料出現在多個路由時，可以為路由加上 tag，之後讓 tag 失效，不必逐一列出路徑：

```python
from fastapi_cachex import cache, invalidate_tags


@app.get("/users")
@cache(ttl=300, tags=["users"])
async def list_users(): ...


@app.get("/users/{user_id}")
@cache(
    ttl=300,
    tags=lambda request: ["users", f"user:{request.path_params['user_id']}"],
)
async def read_user(user_id: int): ...


@app.put("/users/{user_id}")
async def update_user(user_id: int):
    await save_user(user_id)
    await invalidate_tags(f"user:{user_id}")  # 該使用者的項目
    # await invalidate_tags("users") 則會讓清單與每個使用者都失效
```

`tags=` 是名稱的 list，或是一個接收請求並回傳名稱的一般函式。這個函式在該路由的每個請求都會執行（包含命中時），而且對共用同一個快取鍵的請求必須回傳相同的 tag：請從路徑或查詢字串組出 tag，不要用鍵裡沒有的標頭，否則每當 tag 不同，項目就會重新產生並儲存一次。項目儲存之後，只要它的任何一個 tag 被失效，就視為未命中，不論查詢字串、`vary` 變體或主機為何。它在每個後端上都能用，包含 Memcached，因為不需要列舉任何鍵：每個 tag 在後端有一個版本，項目會記住自己儲存時的版本。

- 帶有 tag 的路由命中時會多一次批次的後端讀取；沒有 tag 的路由沒有任何額外成本。
- 失效的項目不會被刪除，而是隨 `ttl` 到期。
- 在路由有這些 tag 之前就儲存的項目（加上 `tags=` 之前，或以其他名稱儲存的）不會被提供：handler 會執行，並帶著 tag 重新儲存。因此從第一次帶 tag 部署起、所有 worker 都跑新版之後，就可以依賴 `invalidate_tags()`。
- tag 的版本是在有回應以它儲存時才建立的。回應沒有被儲存的請求（404、設定了 cookie）不會留下任何東西，所以無法利用由 URL 組成的 tag 來塞滿後端。
- 版本是在 handler 執行之前讀取的，所以若資料在產生回應期間改變，該回應在失效之後不會被提供。
- 這些 tag 與應用層快取共用：見[用 tag 讓一組值失效](APP_CACHE.md#group-invalidation-on-memcached)，其中也說明了 tag 的版本遺失時，以及從沒有 tag 的版本升級期間會發生什麼事。
- tag 的版本在設定的 30 天後到期，屆時該 tag 的每個項目會同時變成未命中，不論它多近才儲存。請在昂貴的路由上使用 [`coalesce`](#concurrent-misses)，讓 handler 在那時每個鍵只執行一次；`serve_stale` 幫不上忙，因為 tag 沒有版本的項目絕不會被提供。如何自己選擇時間點，見[應用層快取](APP_CACHE.md#group-invalidation-on-memcached)。

### 使單一快取路由失效 {#invalidating-a-single-cached-route}

`clear_path`/`clear_pattern` 作用於一整批鍵。若只想刪除某個 `@cache` 裝飾路由會用到的那一筆項目（通常是在資料變更之後），請在變更資料的 handler 中呼叫 `invalidate_path()`。它會以相同的 key builder 重建某個路徑的快取 `GET` 所使用的鍵並刪除：

```python
from fastapi import Request

from fastapi_cachex import cache, invalidate_path


@app.get("/items/{item_id}")
@cache(ttl=300)
async def read_item(item_id: int):
    return await load(item_id)


@app.put("/items/{item_id}")
async def update_item(item_id: int, request: Request):
    await save(item_id)
    return {"invalidated": await invalidate_path(request, f"/items/{item_id}")}
```

`invalidate_path(request, path, key_builder=None, vary=None, *, query=None, sort_query=None)` 的主機、scheme 與標頭取自目前的請求，方法（`GET`）、路徑與查詢則來自它的參數。`path` 是被快取的 handler 看到的路徑：已經過百分比解碼，所以請像上面那樣用解碼後的值組出來，並包含掛載應用程式的前綴。`request.url_for(...).path` 會給出相同的字串，但有兩個例外：在會移除前綴的 proxy 後方（它會加上 `root_path`，而鍵裡沒有），以及路徑參數含有 `?` 或 `#` 時。快取請求的查詢可以放在 `path` 裡（`"/items?page=2"`）或以 `query` 傳入，形式可以是字串、mapping 或成對的序列；沒有查詢時，刪除的是該路徑不帶查詢所儲存的項目。由於 `path` 中的 `?` 代表查詢的開始，路徑內字面上的 `?` 要寫成 `%3F`，也就是目前的 Starlette 在 `request.url.path` 顯示的方式；`%23` 與 `%5C` 也同樣代表 `#` 與 `\`。這三者也代表它們字面上的寫法（用戶端可以送出字面上的 `%23`），兩種解讀的項目都會被刪除。其他的 `%` 都照字面解讀（解碼後的路徑 `/files/100%` 就傳 `"/files/100%"`）。

`invalidate(request)` 是同一個操作，用在你手上已經有請求的時候：它直接以該請求組出鍵，方法也包含在內。因此把 `PUT` 請求本身傳給它不會刪除任何東西，並會記錄一則說明原因的警告，因為 `PUT` 的鍵永遠不會與快取的 `GET` 相符。它只接受 `Request`：傳入路徑字串會拋出 `TypeError`，並指向 `invalidate_path()`。

兩者都在項目存在且已移除時回傳 `True`，否則回傳 `False`，包括尚未設定後端的情況。後端本身的錯誤則會拋給呼叫端（見[後端發生錯誤時](#when-the-backend-fails)）。傳給 `invalidate()` 的請求必須能產生快取路由的鍵：相同的方法、主機、路徑與查詢字串。如果快取路由使用自訂的 `key_builder`、`vary` 或 `sort_query`，兩個函式都要傳入相同的值，否則鍵不會相符：它們無法從路由讀取這些設定。使用 `vary` 時，只會刪除請求本身的標頭值所選中的變體，`clear_path()` 則會移除所有變體。預設情況下，請求的查詢會以 `@cache` 相同的方式排序，因此 `?b=2&a=1` 會刪除為 `?a=1&b=2` 儲存的項目；對設定了 `sort_query=False` 的路由，這裡也要傳入 `sort_query=False`。

### 寫入之後：`invalidate()` 還是 `clear_path()` {#after-a-write-invalidate-or-clear_path}

`invalidate()` 與 `invalidate_path()` 只刪除由你傳入的請求或路徑組出的那一筆項目，包括它的 http 與 https 兩個鍵（0.7.0 起 scheme 是鍵的一部分，而一次寫入會讓兩者都變舊）。`PUT /items/42` 之後，它刪的是 `GET /items/42` 不帶查詢字串的項目；在設定了 `vary` 的路由上，則是請求標頭所選中的那一個變體。以其他鍵呈現同一筆資料的項目會繼續提供舊資料，直到過期為止：`/items/42?fields=name`、包含它的 `/items?page=2` 清單，以及你用 `en` 失效時的 `Accept-Language: fr` 變體。

- 資源只有一個項目，或你只想刪掉那一個時，用 `invalidate_path(request, path)`（或 `invalidate(request)`）。只需一次後端操作，而且在 Memcached 上也可用。
- 資源有多個項目時，用 `clear_path(path, include_params=True)`：它會移除該路徑儲存的所有項目，不論查詢字串、`vary` 變體、主機與方法。請對該筆資料本身與包含它的清單都呼叫一次。只支援 Redis 與記憶體後端：Memcached 無法列舉鍵。
- 資料出現在多個路徑底下，或後端是 Memcached 時，用 [`invalidate_tags(...)`](#by-tag)：為路由加上 tag，一次呼叫就能讓該 tag 底下儲存的所有項目失效。

```python
from fastapi_cachex import CacheBackend


@app.put("/items/{item_id}")
async def update_item(item_id: int, cache: CacheBackend):
    await save(item_id)
    # 先清該筆資料的所有變體，再清清單的每一頁。
    await cache.clear_path(f"/items/{item_id}", include_params=True)
    await cache.clear_path("/items", include_params=True)
```

### 寫入時後端停止運作 {#invalidating-during-an-outage}

使快取失效的操作不會 fail open：`invalidate()`、`invalidate_path()`、`invalidate_tags()` 與 `clear_path()` 會拋出後端的錯誤（Redis 與 Memcached 上為 `BackendUnavailableError`），而此時你自己的寫入已經提交。舊的項目會一直被送出，直到它的 `ttl` 結束（使用 [`serve_stale`](#serving-stale-responses) 時則到 `ttl + stale_ttl`，作為過期的回應送出）。函式庫不會自動重試，因此請依路由能接受的程度決定作法：

- **回應之後再試一次。** 捕捉這個錯誤，以背景任務再執行一次失效；如果只是短暫中斷，項目稍後就會消失。若再次失敗，伺服器會記錄該任務的錯誤。
- **縮短 `ttl`**：對於整個 `ttl` 期間都送出舊資料無法接受的路由，`ttl`（加上 `stale_ttl`）就是一次沒有執行的失效最多讓舊資料留存的時間。
- **快速失敗。** 使用 redis-py 預設的重試策略時，呼叫要好幾秒才會拋出錯誤；請見 [Redis 停止運作時快速失敗](BACKENDS.md#failing-fast-when-redis-is-down)。
- **不要因為快取而讓寫入失敗**：資料已經儲存，回應錯誤只會讓客戶端再送一次。

```python
from fastapi import BackgroundTasks

from fastapi_cachex import BackendUnavailableError, invalidate_tags


@app.put("/items/{item_id}")
async def update_item(item_id: int, background: BackgroundTasks):
    await save(item_id)  # 已提交
    try:
        await invalidate_tags("items")
    except BackendUnavailableError:
        # 回應之後再試一次；在那之前，以及再次失敗時，
        # 舊的項目會一直被送出，直到它們過期。
        background.add_task(invalidate_tags, "items")
```

## 計算命中與未命中 {#counting-hits-and-misses}

`set_event_handler()` 註冊一個函式，快取做了什麼都會通知它，`@cache` 路由與 `CacheManager`／`@cached` 都包含在內。本函式庫不附帶任何指標相依套件；由這個函式把事件轉送到你用來量測的工具：

```python
from prometheus_client import Counter, Histogram

from fastapi_cachex import CacheEvent, set_event_handler

EVENTS = Counter("cache_events_total", "Cache events", ["source", "kind", "route"])
SECONDS = Histogram("cache_answer_seconds", "Time to answer", ["kind", "route"])


def record(event: CacheEvent) -> None:
    route = event.route or ""
    EVENTS.labels(event.source, event.kind, route).inc()
    if event.duration is not None:
        SECONDS.labels(event.kind, route).observe(event.duration)


set_event_handler(record)
```

handler 在請求的路徑上同步執行，每個事件一次：慢的 handler 會拖慢每個請求，因此請只用它更新計數器。再次呼叫 `set_event_handler()` 會取代先前的 handler；若要同時送往指標與追蹤，請在同一個函式中呼叫兩者。handler 拋出的例外絕不會影響請求：它會連同 traceback 記錄在 `fastapi_cachex.events` logger，每分鐘最多一次，並附上這段期間的失敗次數，其餘則以 `DEBUG` 記錄。

| `kind` | 發生時機 |
|---|---|
| `hit`、`miss`、`stale`、`refresh`、`bypass` | 對 `@cache` 路由的 GET 或 HEAD 請求已回應：也就是 [`X-Cache`](#telling-a-hit-from-a-miss) 的值，不論是否設定 `debug_header` 都會回報，handler 拋出例外時也一樣。`source="app"` 時，`hit` 與 `miss` 表示 `CacheManager.get()` 或 `get_or_set()`（因此也包含 `@cached`）有沒有找到值；等待另一個呼叫者算出值的 `get_or_set()` 算是 `hit`，回傳已超過 ttl 的值（[`stale_ttl`](APP_CACHE.md#stale-values)）的則是 `stale`。 |
| `store` | 寫入了一個回應或值。 |
| `invalidate` | `invalidate()`、`invalidate_path()` 或 `CacheManager.delete()` 刪除了一個項目。 |
| `error` | 後端呼叫失敗。對 `@cache`：後端拋出的任何例外，不論請求之後是在沒有快取的情況下繼續處理（`fail_open=True`），還是跟著失敗。對 `CacheManager` 與 `@cached`：只有連不上後端的情況（`BackendUnavailableError`，例外照常拋出）。 |

每個事件都有 `source`（`"http"` 或 `"app"`）、`key`（沒有查詢後端，或該次呼叫不是針對單一鍵時為 None）；對 `@cache` 路由的請求還有 `route`，也就是路由的路徑樣板（`/api/users/{user_id}`，包含被引入的 router 或掛載的應用程式的前綴）；回應請求的事件則有以秒為單位的 `duration`，以及在略過後端或回應沒有被儲存時的 `reason`（[`X-Cache-Reason` 的值](#why-not-cached)）。請用 `route` 當指標的 label，不要用 `key`：鍵裡含有查詢字串、其他用戶端輸入，以及自訂 key builder 加入的任何內容，數量沒有上限。基於同樣的理由，也不要原樣把它寫進日誌。

這個函式會在請求的處理路徑上同步執行，所以請只做遞增計數器這類的事。它必須是一般函式：`async` 函式會以 `TypeError` 拒絕。它拋出的例外會被記錄，不會影響請求。`set_event_handler(None)` 會移除它；沒有設定時不會建立任何事件。`add()`、`increment()`、`has()`、`get_many()`、`set_many()`、`invalidate_tags()` 與各個 `clear*` 方法除了這種 `error` 之外不會回報事件。

在應用層這一側，`error` 表示連不上伺服器：連線被拒絕或重設、逾時。伺服器回覆的錯誤（唯讀的 replica、記憶體不足、值太大）會照常拋出但不會回報，你自己寫的後端也只有在拋出 `BackendUnavailableError` 時才會回報。若要對應用層快取的每一種失敗發出告警，請同時監看例外。

## 監控路由 {#monitoring-routes}

`add_routes()` 會掛載兩個唯讀端點，回報後端目前的內容：

```python
from fastapi import Depends, FastAPI
from fastapi_cachex import add_routes

app = FastAPI()
add_routes(
    app,
    prefix="/admin/cache",  # 預設 "" -> /cached-hits、/cached-records
    include_in_schema=False,  # 預設：不出現在 OpenAPI 中
    dependencies=[Depends(verify_admin)],  # 必填，只能以關鍵字傳入
    include_content_preview=True,  # 預設 False：不含本文預覽
)
```

- `GET {prefix}/cached-hits`：列出每筆快取項目，拆分為 scheme、方法、主機、路徑與查詢（超過 200 位元組的查詢為 `sha256:<十六進位>`），附上 ETag 與到期時間，放在 `entries` 中，並以 `total_entries`、`valid_entries` 與 `expired_entries` 統計項目數，另外列出不重複的快取路徑。雖然路由名稱有 hits，它並不會計算命中次數。舊的 `cached_hits`、`total_hits`、`valid_hits` 與 `expired_hits` 欄位已[在 0.6.0 移除](MIGRATING_0_6.md#cached-hits-fields)。
- `GET {prefix}/cached-records`：列出每筆快取紀錄的大小、到期時間、`media_type`（儲存的回應的媒體類型，沒有時為 `null`），以及在 `include_content_preview=True` 時快取內容前 100 個位元組的預覽。預設 `content_preview` 為 `null`，不會有任何回應本文離開伺服器；鍵、大小與到期時間仍會回報。`content_type` 一律是 `"bytes"`，只為相容而保留；請改讀 `media_type`。

兩個路由都只列出路由項目（格式為 `http:v3|scheme|method|host|path|query` 的鍵）；`CacheManager` 與鎖的鍵都會略過，未使用 `build_cache_key()` 的 `key_builder` 產生的鍵也一樣。

對任一路由的每次請求都會讀取整個快取：後端前綴下的每個項目都會載入回應該請求的行程的記憶體，包含本文，也包含會被略過的 `CacheManager` 值，而且沒有分頁。在很大的 Redis 上這很慢，占用的記憶體也大約等於快取的內容。請在需要查看時才開啟這些路由，不要讓儀表板或健康檢查輪詢它們；若要持續觀察快取，請[統計它的事件](#counting-hits-and-misses)。

> [!WARNING]
> **這些路由本身沒有任何身分驗證。** `include_in_schema=False` 只是讓它們不出現在 OpenAPI 文件中；任何猜到路徑的人都能讀取。它們會暴露整個路由結構（包含查詢字串），設定 `include_content_preview=True` 時還會暴露每個快取回應的開頭。因此 `dependencies` 為必填：請傳入 `dependencies=[Depends(your_auth)]`，或將路由掛載在僅供內部使用的應用程式上。若本機或測試用的應用程式確實要保持開放，請傳入 `dependencies=[]` 明確選擇不設防護。

[`examples/http_cache.py`](https://github.com/allen0099/FastAPI-CacheX/blob/master/examples/http_cache.py) 以環境變數中的權杖保護它們，未設定該變數時路由一律拒絕存取（程式碼註解為英文）：

<!-- fmt:off -->
```python
--8<-- "examples/http_cache.py:admin"
```
<!-- fmt:on -->

> [!NOTE]
> Memcached 無法列舉鍵，因此在 Memcached 上這兩個路由都不會回傳任何內容。
