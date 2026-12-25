# 後端 {#backends}

所有快取，包括 HTTP 回應、`CacheManager` 的值與 `CacheLock` 的鎖，都存放在同一個後端，並在啟動時以 `BackendProxy.set()` 註冊一次。

## 選擇後端 {#choosing-a-backend}

| 情境 | 建議後端 | 原因 |
|----------|---------------------|-----|
| 開發與測試 | MemoryBackend | 快速，無外部依賴 |
| 分散式系統 | Redis | 非同步、有效率，支援依模式清除 |
| 簡單快取 | Memcached | 穩定、成熟（但無法列舉鍵，因此不支援依模式／路徑清除，也無法監控；請以 [tag](HTTP_CACHING.md#by-tag) 清除一組項目） |
| 多行程部署 | Redis | 共用快取、一致性 |

Redis 與 Memcached 後端會以前綴為鍵建立命名空間（預設為 `fastapi_cachex:`，可用 `key_prefix=` 變更），以避免與同一台伺服器上的其他應用程式衝突。`MemoryBackend` 只存在於單一行程內，沒有前綴。

!!! warning "請為每個服務與環境設定各自的 `key_prefix`"
    每個使用 FastAPI-CacheX 的應用程式預設前綴都相同。兩個服務在同一台 Redis 或 Memcached 伺服器上使用預設值時，會讀到彼此的 `CacheManager` 值、共用鎖名稱與 tag（其中一個的 `invalidate_tags("users")` 會丟棄另一個的值），而其中一個的 `clear()` 會清掉另一個的項目。請為每個服務與環境設定前綴，例如 `key_prefix="orders:prod:"`（#585）。在 Memcached 上，不論前綴為何，`clear()` 仍會清空整台伺服器（它送出的是 `flush_all`）。

    請讓前綴以 `:` 之類的分隔符號結尾。在 Redis 上鍵是依前綴比對的，因此 `key_prefix="tenant1"` 的後端也會列出 `key_prefix="tenant10"` 的鍵（監控路由也會讀取它們），它的 `clear()` 也會一併刪除。

部署改變了路由回傳的內容（新的 `response_model`、改名的欄位）時，舊的回應本文仍會被送出，直到項目過期。要重新開始，可以把版本標記放進前綴（`key_prefix=f"orders:{RELEASE}:"`，舊項目會自行過期）、放進有變動的路由的鍵（在 `key_builder` 中使用 `build_cache_key(request, "v2")`），或為這些路由加上 tag，並在部署後呼叫一次 `invalidate_tags()`。

## 記憶體（預設） {#in-memory-default}

若未指定後端，FastAPI-CacheX 預設會使用記憶體快取。這適合開發與測試用途。此後端會自動執行清理工作，每 60 秒移除一次已過期的項目（`MemoryBackend(cleanup_interval=60)`；間隔必須大於 0）。它存入與回傳的都是 `CacheEntry` 的副本，因此修改讀到或寫入的項目不會改變快取內容，與每次讀取都解碼出新項目的 Redis、Memcached 一致（0.4.1 之前，記憶體後端會直接交出存放的物件本身）。

當 `@cache`、`CacheBackend` 或 `AppCache` 因為尚未設定後端而註冊這個後備後端時，`fastapi_cachex.proxy` logger 會在每個行程記錄一次 `WARNING`，因為它的快取是每個行程各自一份：在多個 worker 下，快取失效只會傳到其中一個 worker。這個後備後端也沒有容量上限（見下文的 `max_entries`）。在啟動時明確設定後端即可消除這個警告；明確設定的 `MemoryBackend` 不會記錄這則訊息：

```python
from fastapi_cachex.backends import MemoryBackend
from fastapi_cachex import BackendProxy

backend = MemoryBackend(max_entries=10_000)
BackendProxy.set(backend)
```

> [!NOTE]
> 記憶體快取不適合用於多行程的正式環境。每個行程都各自維護獨立的快取。

建立 `MemoryBackend` 時（不論是明確建立或作為後備後端），如果環境變數 `WEB_CONCURRENCY` 是大於 1 的整數，就會發出 `UserWarning`。uvicorn（`--workers`）與 gunicorn（`-w`）都以這個變數作為預設的 worker 數，Heroku 等平台也會設定它。在多個 worker 下，`invalidate()` 與 `clear*` 方法只會作用於其中一個 worker，`CacheLock` 與 `get_or_set(lock=True)` 只在單一 worker 內互斥，計數器也是每個 worker 各自一份。這項檢查只是提示而非保證：只在命令列指定的 worker 數，或多個單一 worker 的副本，都偵測不到。如果設定了這個變數，但該行程確實是唯一的 worker，可以這樣關閉警告：

```python
import warnings

warnings.filterwarnings("ignore", message="memory backend with several workers")
```

清理 task 會在第一次快取呼叫所在的事件迴圈（event loop）上啟動。若之後的呼叫在另一個迴圈上執行（例如第一個迴圈已關閉），task 會在新的迴圈上重新啟動。關閉應用程式時，`await backend.aclose()` 會取消 task 並等待它結束（參見[關閉後端](#closing-a-backend)）；`stop_cleanup()` 只會要求取消。task 只以弱參考（weak reference）持有後端，因此沒有呼叫 `aclose()` 就被丟棄的後端仍會連同其中的項目一起被釋放，它的 task 則在下次醒來時結束。先前的版本會把這樣的後端一直留在記憶體中，只要它的事件迴圈還存在就不會釋放。

預設沒有容量上限：項目只會在過期時離開，因此記憶體用量會隨「請求速率 × `ttl` × 回應大小」成長，而且每個 worker 各自一份；用戶端也可以刻意變換快取路由的查詢字串來撐大它（見[用戶端變換的查詢字串](HTTP_CACHING.md#varying-query-strings)）。`MemoryBackend(max_entries=10_000)` 限制項目數量：再多存一筆時，會淘汰最久未使用的項目，不論它是否已過期（讀取命中與每一次寫入都算使用）。`lock:` 下尚未過期的鍵不會被淘汰，持有中的 `CacheLock` 預設就放在那裡（見[分散式鎖](LOCK.md)）；淘汰時略過它，也算使用了它一次，因此已過期的鎖可能比較新的值多留一陣子。持有中的鎖可能讓快取超過上限，直到它們被釋放或過期。請別讓用戶端輸入成為可能以 `lock:` 開頭的鍵名（自訂的 `key_builder`、`CacheManager(key_prefix="")`），否則用戶端就能存入在過期前永遠不會被淘汰的項目。請依預期的項目數乘以 worker 數來決定上限，因為每個 worker 各有一份快取；上限計算的是項目數，不是位元組數。

```python
backend = MemoryBackend(max_entries=10_000)
```

`clear_pattern()` 在所有平台上都以區分大小寫的方式比對完整的鍵，與 Redis 相同。萬用字元語法採用 Python 的 `fnmatch`，與 Redis 有兩處不同：否定字元類別要寫 `[!...]`（Redis 為 `[^...]`）；跳脫特殊字元要放進中括號，例如 `[*]`（Redis 另外也接受 `\*`）。`*`、`?` 與 `[abc]` 在兩者上的行為相同。

## Redis {#redis}

以 `uv add "fastapi-cachex[redis]"` 安裝此 extra。

```python
from fastapi_cachex.backends import AsyncRedisCacheBackend
from fastapi_cachex import BackendProxy

backend = AsyncRedisCacheBackend(host="127.0.0.1", port=6379, db=0)
BackendProxy.set(backend)
```

使用這些預設值時，Redis 停止運作後，一個請求要過好幾秒才會放棄後端（redis-py 7.x 更久）；讓它在一秒內失敗的設定，請見 [Redis 停止運作時快速失敗](#failing-fast-when-redis-is-down)。

- 完全非同步的實作
- 支援依模式清除鍵
- 使用 SCAN 而非 KEYS，可安全用於正式環境（不會阻塞）。但 SCAN 仍會走過整個資料庫，不論符合與否，大約每 100 個鍵一次往返：在存有 200,000 個其他鍵的 Redis 上，`clear_path()` 與 `clear_pattern()` 約需 2,000 次往返。在寫入路徑上，建議改用 [tag](HTTP_CACHING.md#by-tag)，它只需固定的少數幾個指令（#584）。
- 預設以 `fastapi_cachex:` 前綴建立命名空間；多租戶情境可傳入 `key_prefix="myapp:cache:"`
- `clear()`、`clear_pattern()` 與 `clear_path()` 只刪除這個後端 `key_prefix` 之下的鍵；同一台伺服器上其他應用程式的鍵不受影響
- 只有傳給 `clear_pattern()` 的模式是萬用字元（glob）模式。鍵前綴與傳給 `clear_path()` 的路徑都以字面值比對，因此其中的 `*`、`?`、`[` 或 `]` 不會觸及前綴以外的鍵，也不會漏掉該路徑
- `clear_pattern()` 比對的是邏輯鍵，也就是不含後端前綴的鍵，並一律自行加上前綴，因此模式中不要寫出前綴。以前綴開頭的模式不會被去掉前綴：它只會比對到本身以前綴開頭的邏輯鍵（見[遷移至 0.4.0](MIGRATING_0_4.md#redis-clear-pattern)）

**從模型設定**：`RedisConfig` 是具有相同設定項的 pydantic 模型，並會驗證其範圍（連接埠範圍、`db >= 0`、`protocol` 為 2 或 3），當設定來自環境變數或設定檔時很方便：

```python
from fastapi_cachex.backends import AsyncRedisCacheBackend
from fastapi_cachex.backends.config import RedisConfig

config = RedisConfig(
    host="127.0.0.1",
    port=6379,
    password=None,  # SecretStr | None
    db=0,
    socket_timeout=1.0,  # 秒；適用於讀取／寫入
    socket_connect_timeout=1.0,
    retries=None,  # None：使用 redis-py 的重試策略；0：第一次錯誤就失敗
    key_prefix="fastapi_cachex:",
    protocol=2,  # RESP 版本，2 或 3
)
backend = AsyncRedisCacheBackend.load_from_config(config)
BackendProxy.set(backend)
```

用戶端直接讀取原始位元組，項目則以 UTF-8 JSON 寫入。沒有 `encoding` 選項：0.4.0 已從 `RedisConfig` 與 `AsyncRedisCacheBackend` 移除它，傳入 `encoding` 或 `decode_responses` 給後端會引發 `TypeError`。請參閱[遷移至 0.4.0](MIGRATING_0_4.md#redis-encoding)。

除非你需要 RESP3 的功能，*而且*你的 `hiredis` 建置支援它（RESP3 需要 hiredis >= 3.0），否則請保留 `protocol=2`。Redis 8.0 支援 RESP3，但較舊的 hiredis 會無法協商使用它。

完整可執行範例（英文）：[`examples/redis_backend.py`](https://github.com/allen0099/FastAPI-CacheX/blob/master/examples/redis_backend.py)。

### URL、TLS、ACL 使用者與 Sentinel {#redis-connecting}

代管的 Redis 通常要求 TLS、ACL 使用者，或兩者都要。可以給後端一個 URL，格式與 redis-py 的 `from_url` 相同（`redis://`、TLS 用 `rediss://`、socket 用 `unix://`），或用參數傳入相同的設定：

```python
from fastapi_cachex.backends import AsyncRedisCacheBackend

# TLS 與 ACL 使用者，以 URL 指定 ...
backend = AsyncRedisCacheBackend.from_url(
    "rediss://cache-user:secret@redis.example.com:6380/0",
    key_prefix="myapp:",
)

# ... 或以參數指定
backend = AsyncRedisCacheBackend(
    host="redis.example.com",
    port=6380,
    username="cache-user",
    password="secret",
    ssl=True,
)
```

`from_url(url, **kwargs)` 等同於 `AsyncRedisCacheBackend(url=url, **kwargs)`，而 `key_prefix`、逾時、`protocol` 與 redis-py 的選項照舊傳入。使用 URL 時：

- 不會用到 `host` 與 `port`。`password`、`db` 與 `username` 只在 URL 沒有指定時才套用，所以不含憑證的 URL 可以搭配從 secret store 取得的密碼。
- TLS 由 `rediss://` scheme 決定。URL 與 `ssl=` 或 `connection_pool=` 一起傳入會拋出 `CacheXError`。
- URL 查詢字串中的選項（`?socket_timeout=5`）優先於同名的參數。`decode_responses` 與 `encoding` 寫在那裡也會被拒絕，和當作參數傳入時一樣。
- 重試策略與用 `host`、`port` 建立的後端相同（redis-py 的預設值，見[快速失敗](#failing-fast-when-redis-is-down)），除非傳入 `retry=`。在 0.5.4 中，由 URL 建立的後端不會重試。

`username`、`ssl` 以及其他 `ssl_*` 選項（`ssl_ca_certs`、`ssl_cert_reqs` 等）是 redis-py 自己的參數，會直接交給它的用戶端。`RedisConfig` 也有 `username`、`ssl` 與 `url` 欄位，規則相同；`url` 是 `SecretStr`，因為它可能含有密碼。

使用 **Sentinel** 時，請建立 redis-py 的連線池並以 `connection_pool=` 傳入。此時後端的 `host`、`port`、`password`、`db`、逾時與 `protocol` 都不會用到，所以需要的設定請放在連線池上，並自行關閉連線池（見[關閉後端](#closing-a-backend)）：

```python
from redis.asyncio.sentinel import Sentinel, SentinelConnectionPool

from fastapi_cachex.backends import AsyncRedisCacheBackend

sentinel = Sentinel([("sentinel-1", 26379), ("sentinel-2", 26379)], socket_timeout=1.0)
pool = SentinelConnectionPool(
    "mymaster", sentinel, socket_timeout=1.0, socket_connect_timeout=1.0
)
backend = AsyncRedisCacheBackend(connection_pool=pool)
```

**不支援 Redis Cluster。** 後端使用單節點用戶端：`SCAN` 只會看到一個節點，而 `delete_many()`、`get_many()`、`set_many()` 與 `clear*` 方法背後的多鍵指令在跨 hash slot 時會失敗。

### Redis 停止運作時快速失敗 {#failing-fast-when-redis-is-down}

`@cache` 會 [fail open](HTTP_CACHING.md#when-the-backend-fails)，但要等後端放棄之後才會。redis-py 8 預設會將因連線錯誤或逾時而失敗的指令重試 10 次，並採用指數退避，每次嘗試之間最多等待 1 秒。在 Redis 拒絕連線時，每次 `get` 或 `set` 因此要約 3 到 4 秒才會失敗。快取請求只需付出一次：讀取失敗後，`@cache` 不會再嘗試寫入。若主機完全沒有回應，11 次嘗試中的每一次還要等待 `socket_connect_timeout`（預設 1 秒），每個指令約 15 秒。redis-py 7.x 則改為重試 3 次，每次嘗試之間最多等待 10 秒：在 Redis 拒絕連線時，每個指令約 7 秒。

後端本身沒有具名的關鍵字引數都會傳給 redis-py 用戶端，因此可以在這裡設定重試策略與逾時：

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

使用這些設定時，被拒絕的連線會立即失敗，無法連線的主機約在 0.25 秒後失敗（`socket_connect_timeout`），而接受連線卻不回應的 Redis（被暫停或過載）則在 0.5 秒後失敗（`socket_timeout`）。代價如下：

- 不重試時，單一暫時性錯誤（例如指令執行到一半時連線被重設）會讓該指令失敗。`Retry(NoBackoff(), 1)` 會立即重試一次。
- `socket_timeout` 也會限制較慢的回覆。兩個逾時都應設定得比你平常的 Redis 延遲高，包括快取最大項目時的延遲。
- 這些設定適用於後端送出的所有指令，而不只是 `@cache`。`CacheManager` 與 `CacheLock` 不會 fail open，而是拋出 [`BackendUnavailableError`](#backend-unavailable)，它們也會更早收到這些錯誤。

使用 `RedisConfig` 時，`retries=0`（或 `retries=1`）會得到相同的重試策略：`Retry(NoBackoff(), retries)`。帶有退避的策略則以 `retry=` 傳給建構函式。

### 連線池大小 {#redis-pool-size}

redis-py 8 預設把一個客戶端的連線池上限設為 100 條連線（redis-py 7 沒有上限），而遇到所有連線都在使用中的指令會立刻以「Too many connections」失敗，不會等待。`@cache` 會把這當成 Redis 停止運作：請求以不快取的方式回應（`X-Cache-Reason: read-failed`），`CacheManager` 與 `CacheLock` 則拋出 [`BackendUnavailableError`](#backend-unavailable)。即使 Redis 一切正常，同時處理超過 100 個請求的 worker 也可能遇到。請替後端提供 `BlockingConnectionPool`，它會在有限的時間內等待空出的連線，並依一個 worker 同時處理的請求數決定大小：

```python
from redis.asyncio import BlockingConnectionPool

from fastapi_cachex.backends import AsyncRedisCacheBackend

pool = BlockingConnectionPool(
    host="redis",
    max_connections=200,  # 每個 worker 行程
    timeout=0.5,  # 等待空出連線的秒數
    socket_timeout=1.0,
    socket_connect_timeout=1.0,
)
backend = AsyncRedisCacheBackend(connection_pool=pool)
```

若整個 `timeout` 期間所有連線都在使用中，指令會以和上面相同的方式失敗。與 Sentinel 一樣，此時不會使用後端本身的 `host`、`port`、`password`、`db`、逾時設定、`protocol` 與 `retry=`：請在連線池上設定它們（例如在那裡設定 `retry=Retry(NoBackoff(), 0)`），連線池也要由你自己關閉（見[關閉後端](#closing-a-backend)）。Redis 的 `maxclients`（預設 10000）必須涵蓋 `max_connections` 乘以 worker 數。

### 限制 Redis 的記憶體 {#redis-memory}

Redis 預設沒有記憶體上限（`maxmemory 0`），項目會一直保留到 TTL 結束，用戶端變換快取路由的查詢字串就會撐大伺服器的記憶體（[用戶端變換的查詢字串](HTTP_CACHING.md#varying-query-strings)）。請設定 `maxmemory`，以及達到上限時會淘汰的策略：只存放快取的伺服器用 `allkeys-lru`，否則用只淘汰有 TTL 之鍵的 `volatile-lru`。在預設策略 `noeviction` 下，記憶體用滿的伺服器會拒絕寫入：`@cache` 會記錄錯誤，並在不儲存的情況下回應（除非設了 `fail_open=False`），但對那台伺服器其他會存入資料的寫入（取得 `CacheLock`、`AppCache` 寫入、計數器）也都會失敗。

```text
maxmemory 512mb
maxmemory-policy allkeys-lru
```

除了 `noeviction` 以外的每種策略，也會淘汰持有中的 `CacheLock` 鎖；必須維持的鎖請放在自己的伺服器上（[分散式鎖](LOCK.md#behavior)）。tag 的版本也可能被淘汰，使帶有該 tag 的項目視為未命中。

## Memcached {#memcached}

以 `uv add "fastapi-cachex[memcached]"` 安裝此 extra。0.3.8 之前這個 extra 名為 `memcache`，0.4.0 已移除這個名稱。安裝時遇到不存在的 extra 只會顯示警告，因此 `fastapi-cachex[memcache]` 會裝好套件但不含 `pymemcache`，建構 `MemcachedBackend` 時才會拋出錯誤。請參閱[遷移至 0.4.0](MIGRATING_0_4.md#memcache-extra)。

```python
from fastapi_cachex.backends import MemcachedBackend
from fastapi_cachex import BackendProxy

backend = MemcachedBackend(
    servers=["localhost:11211"],
    connect_timeout=0.5,  # 建立連線的秒數上限
    timeout=1.0,  # 等待回應的秒數上限
)
BackendProxy.set(backend)
```

`connect_timeout` 與 `timeout`（單位為秒；預設皆為 1，[0.6.0 之前為 5](MIGRATING_0_6.md#memcached-timeouts)）限制每次建立連線與每次等待回應的時間；會送出多個指令的呼叫（`delete_many`、compare-and-write 類操作）可能耗時 `timeout` 的數倍。每次 Memcached 呼叫都在工作執行緒中執行，並佔用該執行緒直到伺服器回應或逾時，因此若不希望無法連線的伺服器拖住執行緒池，請讓這兩個值保持在低點。

**限制**：

- Memcached 協定不支援依模式清除鍵（`clear_pattern`）：它會回傳 0 並發出 `RuntimeWarning`
- 無法列舉鍵：`get_all_keys()`／`get_cache_data()` 會回傳空結果（並發出 `RuntimeWarning`），因此監控路由不會顯示任何內容
- `clear_path()` 找不到 HTTP 快取項目：它只會刪除名稱與路徑完全相同的鍵，忽略 `include_params`，而且每次呼叫都會發出 `RuntimeWarning`。資料變更後要刪除某個快取路由的項目，請在寫入的 handler 中呼叫 [`invalidate_path(request, path)`](HTTP_CACHING.md#invalidating-a-single-cached-route)，它會重建完全相同的鍵；或為這些路由加上 tag，並呼叫 [`invalidate_tags()`](HTTP_CACHING.md#by-tag)，它在 Memcached 上也能運作
- `backend.clear()`（`MemcachedBackend.clear()`）會發出 `flush_all`，清空整台 Memcached 伺服器，而不只是這個命名空間，且每次呼叫都會發出 `RuntimeWarning`。`CacheManager.clear()` 則不同：它需要列舉鍵，因此在 Memcached 上不會刪除任何東西（見[應用層快取](APP_CACHE.md)）
- Memcached 會拒絕的鍵（超過 250 位元組、含空白字元或非 ASCII 字元）會改以其 SHA-256 摘要儲存，摘要前面仍帶著 `key_prefix`。因此建立後端時會先檢查前綴本身：含空白字元、控制字元或非 ASCII 字元，或長度達 250 位元組以上的前綴會拋出 `ValueError`；超過 186 位元組、放不下 64 個字元摘要的前綴則會發出警告（0.4.1 之前，這類前綴會讓呼叫以 `MemcacheIllegalInputError` 失敗）
- 過期時間落在 2038-01-19 之後的 `ttl` 會拋出 `ValueError`（見 [TTL 值](#ttl-values)）
- 超過伺服器項目大小上限（預設 1 MB，可用 `memcached -I` 調整）的值會被拒絕（[`compress_min_size`](#compressing-large-entries) 可以讓數倍於此的 JSON 與其他文字放得進去）。`@cache` 會記錄該錯誤，並照常送出不儲存的回應（見[後端發生錯誤時](HTTP_CACHING.md#when-the-backend-fails)）。`CacheManager`（`set`、`add`、`get_or_set`）、`@cached` 以及直接呼叫 `set()`、`set_if_absent()` 與 `set_if_equals()` 則會拋出 `ValueTooLargeError`，它是 `CacheXError`，訊息中會列出編碼後的大小與鍵的 [`key_ref`](HTTP_CACHING.md#when-the-backend-fails)。不會儲存任何內容，而且伺服器還會移除被拒絕的 `set()` 原本要取代的值，因此之後讀取該鍵會是不存在；被拒絕的 `set_if_absent()` 則會保留既有的值。`set_many()` 中只要有一個值超過上限也會拋出這個錯誤，而這一批的其他項目可能已經存入（見[批次讀寫](#batch-reads-and-writes)）。這個錯誤會串接 pymemcache 的 `MemcacheServerError`，同時也是該型別的實例，而 0.5.4 之前這些呼叫端收到的就只有後者
- 若需要依模式清除快取，請考慮使用 Redis 後端

同步的 pymemcache 用戶端在工作執行緒中執行，並使用連線池，因此並行的請求絕不會共用同一個 socket。寫入會等待伺服器確認（`default_noreply=False`），因此只要 `set()` 返回，就能從連線池中的任何連線讀到該值。每次呼叫只切換到工作執行緒一次，多步驟的[原子操作](#atomic-backend-primitives)也是如此。`delete_many()` 在這一次呼叫中逐一對每個鍵送出 `DELETE`，並回傳實際存在的鍵數；0.3.8 之前它每個鍵都要切換一次執行緒，回傳的是傳入的鍵數。

伺服器無法連線時，所有要送往它的呼叫都會拋出 [`BackendUnavailableError`](#backend-unavailable)，一秒後會再嘗試連線。0.3.8 之前，失敗後一秒內的呼叫會回傳虛構的結果：`get()` 當成未命中、`set()` 沒有任何反應（寫入遺失）、`increment()` 當成新的計數器並回傳 0。設定多台伺服器時，失敗的那台會立即移出輪替，它的鍵會改由其餘伺服器處理，直到它恢復回應。同時在同一台伺服器上失敗的多個呼叫，每一個都會拋出 `BackendUnavailableError`。先前的版本可能改為拋出 `KeyError`、`ValueError` 或 `RuntimeError`，因為 pymemcache 的 `HashClient` 更新失敗伺服器表時沒有加鎖，也可能讓失敗的伺服器永遠留在輪替之外；後端現在會在鎖內更新這張表。

Memcached 的記憶體受 `-m` 選項限制（預設 64 MB）。用滿時，它會淘汰最久未使用的項目，因此變換快取路由查詢字串的用戶端只會把其他項目擠出去，不會讓記憶體成長。鎖與 tag 的版本也會以同樣方式被淘汰（[分散式鎖](LOCK.md#behavior)）。

## 關閉後端 {#closing-a-backend}

每個後端都有 `aclose()`，用來釋放它持有的連線與背景工作。請在關閉應用程式時，於 FastAPI lifespan 的結尾呼叫它，如 [`examples/redis_backend.py`](https://github.com/allen0099/FastAPI-CacheX/blob/master/examples/redis_backend.py) 所示（程式碼註解為英文）：

<!-- fmt:off -->
```python
--8<-- "examples/redis_backend.py:lifespan"
```
<!-- fmt:on -->

每種後端都適用同一個 lifespan。後端也是非同步 context manager，因此 `async with MemcachedBackend(servers=[...]) as backend:` 會在區塊結束時關閉它，區塊拋出例外時也一樣。

| 後端 | `aclose()` |
|------|------------|
| `MemoryBackend` | 取消清理 task 並等待它結束 |
| `AsyncRedisCacheBackend` | 關閉 redis-py 用戶端，以及它自己建立的連線池 |
| `MemcachedBackend` | 在工作執行緒中關閉連往每台伺服器的所有連線池 socket |

- 多次呼叫 `aclose()` 是安全的。
- 後端擁有它自己建立的用戶端，因此 `aclose()` 也會關閉 `backend.client`；請關閉後端，而不要直接操作用戶端。你自行建立並以 `connection_pool=` 傳入的 Redis 連線池不會被關閉，與 redis-py 的做法相同：誰建立連線池，就由誰關閉。
- 關閉後的後端並不會被鎖住：Redis 與 Memcached 用戶端會在下一次呼叫時重新連線，`MemoryBackend` 也會重新啟動清理 task，因此在 `aclose()` 之後又使用的後端需要再呼叫一次 `aclose()`。
- `BackendProxy.set(None)` 只會取消註冊後端，不會關閉它。
- 自訂後端會從 `BaseCacheBackend` 繼承一個什麼都不做的 `aclose()`；若後端持有連線或背景工作，請覆寫它。
- 若不呼叫 `aclose()`，開啟中的 socket 只會由垃圾回收器關閉，關閉應用程式時可能會產生 `ResourceWarning`。0.3.9 之前只有 `MemoryBackend` 有 `aclose()`，Redis 與 Memcached 後端要透過 `backend.client` 關閉。
- 請在 Redis 後端的事件迴圈結束之前關閉它。它的連線屬於開啟它們的那個迴圈：在之後的迴圈上（第二次 `asyncio.run()`、每個測試各自的迴圈），每個碰到這種連線的呼叫都會在 redis-py 丟棄該連線時失敗，拋出 `BackendUnavailableError: Event loop is closed`（在 `@cache` 中則是記錄下來的未命中），而垃圾回收器會為每條連線回報一個 `ResourceWarning`，這會讓把警告轉為錯誤的測試失敗。在之後的迴圈上呼叫 `aclose()` 會一次丟棄所有這類連線（0.7.0 之前它會改為拋出 `RuntimeError`）；以 `connection_pool=` 傳入的連線池則交給建立它的人處理。它無法避免 `ResourceWarning`：先前的迴圈留下的 socket 只有那個迴圈能關閉，因此垃圾回收器仍會回報它們。

## 壓縮大型項目 {#compressing-large-entries}

數百 kB 的 JSON 回應會原樣儲存：佔用伺服器的記憶體、每次命中都要花網路時間，而在 Memcached 上，項目一旦超過項目大小上限就完全無法儲存。Redis 與 Memcached 後端的 `compress_min_size` 會把至少這麼多位元組的項目以標準函式庫的 zlib 壓縮後再儲存：

```python
backend = AsyncRedisCacheBackend(compress_min_size=4096)
backend = MemcachedBackend(servers=["127.0.0.1:11211"], compress_min_size=4096)
```

`RedisConfig` 也有同名欄位。預設為關閉。

| 儲存的項目（JSON 記錄清單） | 壓縮後 | 每次寫入多花的時間 | 每次命中多花的時間 |
|---|---|---|---|
| 14 kB | 3.4 kB（24%） | 0.09 ms | 0.04 ms |
| 140 kB | 32 kB（23%） | 1.0 ms | 0.5 ms |
| 1.4 MB | 317 kB（22%） | 9.7 ms | 5.7 ms |

以上是在單一機器、CPython 3.15 上量測的結果；請參考比例，而不是毫秒數。與門檻比較的是儲存項目的大小（本文、標頭與中繼資料組成的 JSON），會比回應本文略大。

- **在 Redis 上，以及在 Memcached 上讀取時，這些時間花在事件迴圈上。** 這是在處理該請求的 task 裡進行的 CPU 運算，因此數 MB 的項目會讓同一個 worker 的其他請求等上那幾毫秒（Memcached 的寫入是在送出它的工作執行緒裡壓縮的）。把門檻設為幾 kB，可以讓沒什麼好處的小項目維持不壓縮。
- **每個讀取端都看得懂兩種形式**，不論自己的設定為何，因此門檻可以隨時調整或關閉，設定不同的後端也可以共用同一台伺服器。比較後寫入的操作比較的是項目，而不是儲存的位元組，所以鎖與 `add()` 不受影響。
- **請等所有行程都執行 0.6.3 以上的版本後再啟用。** 較舊的版本會把壓縮過的項目讀成未命中。
- **不能搭配會解碼回覆的 Redis 連線池。** 以 `decode_responses=True` 建立的 `connection_pool` 無法讀取壓縮過的項目，因為它不是文字：`compress_min_size` 搭配這種連線池會拋出 `CacheXError`，而使用這種連線池的後端也不能和會壓縮的後端共用同一台伺服器。
- 超過 16 MiB 的文件不會壓縮；解壓縮後會超過這個大小的值則讀成未命中（較早的版本允許 256 MiB）。在 Memcached 上，這樣的文件通常會超過項目大小上限，因此完全不會被快取。
- 計數器永遠不會被壓縮；記憶體後端沒有這個選項，因為它以物件保存項目。
- 在 Memcached 上，項目大小上限是對壓縮後的項目計算的，因此數 MB 的 JSON 回應也放得進預設的 1 MB。本身已經壓縮過的內容（圖片、壓縮檔）不會變得比原本小。

## 伺服器無法使用時 {#backend-unavailable}

Redis 或 Memcached 伺服器無法連線時，後端會拋出 `BackendUnavailableError`（它是 `CacheXError` 的子類別）。這包括連線被拒絕或被重設、逾時，以及 Memcached 伺服器被移出輪替（「All servers seem to be down」）。記憶體後端永遠不會拋出它。因此想處理「快取掛了」的程式碼，不論設定的是哪種後端，只需要一個 `except`：

```python
from fastapi_cachex import AppCache, BackendUnavailableError


@app.get("/report")
async def report(cache: AppCache) -> dict[str, int]:
    try:
        return await cache.get_or_set("report", build_report, ttl=300)
    except BackendUnavailableError:
        return build_report()  # 快取無法使用時，直接產生不經快取的結果
```

這個錯誤會串接用戶端原本的例外（`__cause__`），而且同時也是該例外型別的實例：Memcached 的連線被拒絕時，它既是 `BackendUnavailableError` 也是 `ConnectionRefusedError`；Redis 的則既是 `BackendUnavailableError` 也是 `redis.exceptions.ConnectionError`。0.5.1 之前寫好、直接捕捉用戶端例外的 `except` 仍然有效。與連線無關的錯誤不會被轉換成它：無效的參數、存放了其他內容的鍵、Memcached 因過大而拒絕的值（這是 `ValueTooLargeError`，見 [Memcached](#memcached)）。

`@cache` 不受影響：遇到任何後端錯誤（包括這個）都會 [fail open](HTTP_CACHING.md#when-the-backend-fails)。`CacheManager`、`CacheLock` 與直接呼叫後端時，則會把它往外拋出。

## 後端的原子操作 {#atomic-backend-primitives}

每個後端都在 `get`／`set`／`delete` 之上提供原子操作，供會被許多並行請求讀寫的值使用：

```python
import secrets

from fastapi_cachex import BackendProxy
from fastapi_cachex.types import CacheEntry

backend = BackendProxy.get()

# 固定時間窗計數器：首次使用時建立，`ttl` 只在那時套用。
hits = await backend.increment(f"resend:{user_id}", ttl=86400)
if hits > 3:
    raise TooManyRequests()

# 一次性的值：多個並行呼叫者中恰好只有一個會取得該項目。
grant = await backend.get_and_delete(f"grant:{token}")

# 鎖／名額：只在未被占用時取得，且只在仍屬於你時釋放。
owner = CacheEntry(fingerprint="lock", content=secrets.token_bytes(16))
if await backend.set_if_absent(f"stream:{user_id}", owner, ttl=300):
    try:
        ...
    finally:
        await backend.delete_if_equals(f"stream:{user_id}", owner)
```

- `increment(key, delta=1, ttl=None) -> int`：記憶體後端以單一步驟執行讀取—修改—寫入，Redis 執行 Lua 腳本（`EXISTS` + `INCRBY` + `EXPIRE`），Memcached 則使用 `ADD` + `INCR`/`DECR`（Memcached 的計數器最低停在 0）。Memcached 以整秒計時，因此 `ttl` 很短的新計數器可能在 `ADD` 與 `INCR` 之間就過期；此時 Memcached 會重試 `ADD` + `INCR`，從 `delta` 開始新的時間窗，只有連續 16 次嘗試計數器都消失時才拋出 `CacheXError`。計數器可透過 `get()` 讀到，形式為 fingerprint 為 `COUNTER_FINGERPRINT`、內容為十進位數值的 `CacheEntry`，因此 `delete`／`clear*` 與監控路由都會把它當成一般項目處理。對存放其他內容的鍵執行 increment，在每個後端上都會拋出 `CacheXError`，即使是本文剛好是數字的快取回應也一樣。以 `set(key, counter_entry(n))` 寫入的計數器在每個後端上都可以 increment，前提是 `n` 在伺服器計數器的範圍內：Redis 的計數器是 signed 64 位元，因此在它上面 `n` 必須介於 -2**63 到 2**63 - 1 之間；Memcached 的計數器沒有正負號，因此在它上面 `n` 必須介於 0 到 2**64 - 1 之間。對超出該範圍的計數器執行 increment 會拋出 `CacheXError`。記憶體後端與基底類別的後備實作同樣使用 signed 64 位元的範圍。在每個後端上，結果會超出範圍的 increment 都會拋出 `CacheXError`，並保持計數器不變（0.4.1 之前，Redis 會拋出它自己的 `ResponseError`，Memcached 會繞回成很小的數字，記憶體後端則會無限制地增長）。Memcached 是在 `INCR` 之後才偵測到繞回，再以第二個 `INCR` 復原，因此在兩者之間對同一個鍵執行的 increment 或 decrement 可能會看到繞回後的值。`delta` 必須是 signed 64 位元範圍內的 `int`，否則會在存取後端之前拋出 `TypeError` 或 `ValueError`。
- `get_and_delete(key) -> CacheEntry | None`：記憶體後端以單一步驟 pop，Redis 使用 `GETDEL`（伺服器 6.2 以上），Memcached 使用 `GETS` + `exptime=-1` 的 `CAS` 寫入（若中間有其他寫入者替換了值則會重試；連續 16 次都被替換時會拋出 `CacheXError`，而不是當成鍵不存在）。`CacheManager.delete` 與 `invalidate()` 都建立在它之上。
- `set_if_absent(key, value, ttl=None) -> bool`：只在 `key` 不存在時儲存 `value`（已過期的鍵視為不存在），並回報是否有寫入。記憶體後端以單一步驟檢查，Redis 使用 `SET NX EX`，Memcached 使用 `ADD`。
- `delete_if_equals(key, expected) -> bool`：只在 `key` 仍存放 `expected` 時才移除它，因此項目已過期的持有者無法釋放已被他人取得的鎖。請在你儲存的項目中放入唯一的權杖，並以同一個項目釋放。記憶體後端以單一步驟比較，Redis 透過 Lua 腳本刪除，並在腳本中重新檢查先前比較過的值，Memcached 則使用 `GETS` + 一個讓項目立即過期的 `CAS` 寫入（傳統協定的 `DELETE` 不接受 CAS 權杖）。
- `expire_if_equals(key, expected, ttl) -> bool`：只在 `key` 仍存放 `expected` 時，才把它的 TTL 更新為 `ttl` 秒，因此長時間執行的鎖持有者可以續約租期，而不會在鎖已過期時動到別人的鎖。`ttl` 為必填：傳入 `None` 會引發 `TTLTypeError`。記憶體後端以單一步驟更新，Redis 先在 Python 中比較，再執行 Lua 腳本（`GET` 比較 + `EXPIRE`），Memcached 則使用 `GETS` + 以新 exptime 寫回相同位元組的 `CAS`（`TOUCH` 不接受 CAS 權杖）。
- `set_if_equals(key, expected, value, ttl=None) -> bool`：只在 `key` 仍存放 `expected` 時才儲存 `value`。這是 compare-and-set：若呼叫端讀取之後有任何操作變更、刪除了該鍵，或它已過期，寫入就會失敗。記憶體後端以單一步驟比較，Redis 先在 Python 中比較，再執行 Lua 腳本（`GET` 比較 + `SET`，設定了 `ttl` 時加上 `EX`），Memcached 則使用 `GETS` + 寫入新值的 `CAS`。

這六個方法在 `BaseCacheBackend` 上都有非原子性的後備實作，因此只實作抽象方法的第三方後端仍可運作，但沒有這些保證：並行的 `increment()` 會遺失計數、多個 `add()` 都會成功、`CacheLock`（以及使用它的 `get_or_set(lock=True)` 與 `coalesce="distributed"`）會讓多個持有者同時進入，而後備的 `increment()` 每次呼叫都會重新套用 `ttl`，因此時間窗會往後滑動。自 0.6.3 起，每個後端類別第一次呼叫某個後備實作時，會發出指名該方法的 `RuntimeWarning`（以 `warnings.warn` 發出，因此以 `-W error` 執行的測試會因此失敗）；覆寫它們才能得到真正的原子性，也不會再有警告。這些後備實作依賴 `delete()` 回傳鍵是否存有項目；仍像 0.3.x 一樣回傳 `None` 的 `delete()` 會發出警告，並在 0.5.0 之前視為已移除（見 [delete() 的回傳值](MIGRATING_0_4.md#backend-delete)）。

在抽象方法中，`clear_path()` 必須判斷哪些鍵是某個路徑的 HTTP 項目。`CacheKey.is_for_path(key, path, include_params)`（來自 `fastapi_cachex.cache_key`）就是內建後端使用的判斷：它會解析鍵，因此會跟著鍵格式變更，兩種 scheme 都包含在內。

完整可執行範例（英文）：[`examples/rate_limit.py`](https://github.com/allen0099/FastAPI-CacheX/blob/master/examples/rate_limit.py)。

### 批次讀寫 {#batch-reads-and-writes}

`get_many` 與 `set_many` 對每台伺服器只用一次往返就讀取、寫入多個鍵。`CacheManager.get_many()` 與 `set_many()` 建立在它們之上。

```python
await backend.set_many({"a": entry_a, "b": entry_b}, ttl=300)
found = await backend.get_many(["a", "b", "c"])  # {"a": entry_a, "b": entry_b}
```

- `get_many(keys) -> dict[str, CacheEntry]`：以鍵為索引回傳找到的項目。不存在、已過期，或存放的位元組不是項目的鍵不會出現在結果中；重複傳入的鍵只讀取一次。記憶體後端以單一步驟讀取，Redis 送出一個 `MGET`，Memcached 對每台伺服器送出一個帶有所有鍵的 `get`。`keys` 為空時不會有任何 I/O。
- `set_many(entries, ttl=None) -> None`：儲存 mapping 中的每個項目，全部使用同一個 `ttl`，而 `ttl` 會在寫入任何內容之前先驗證。mapping 為空時不會有任何 I/O。這一批寫入是否具原子性取決於後端：
    - **記憶體**：具原子性。整批以單一步驟儲存，中間沒有 `await`。設定了 `max_entries` 時，超過上限的一批只會保留最後 `max_entries` 個項目（有鎖被持有時會更少）。
    - **Redis**：具原子性。在單一 `MULTI`/`EXEC` 中對每個項目各送一個 `SET`（`MSET` 不接受過期時間），一次往返送出。並行的讀取者只會看到整批或完全看不到；被伺服器拒絕的一批（例如已達記憶體上限）不會儲存任何內容。
    - **Memcached**：不具原子性。項目以每台伺服器一批 `set` 指令送出，伺服器各自儲存每一個。若其中一個值超過項目大小上限，呼叫會拋出 `ValueTooLargeError`，訊息中列出這一批裡最大的值的大小與鍵的 `key_ref`，而其他項目可能已經存入。伺服器在途中斷線，或多台伺服器中有一台失敗時也是如此。

兩者在 `BaseCacheBackend` 上都有後備實作，對每個鍵各呼叫一次 `get` 或 `set`，因此第三方後端不必覆寫它們也能運作。`set_many` 的後備實作會在第一個拋出例外的 `set` 停下，在它之前的項目則已存入。

## TTL 值 {#ttl-values}

每個 `ttl` 參數（`set`、`set_many`、`set_if_absent`、`set_if_equals`、`increment`，以及建立在它們之上的 `CacheManager` 與 `CacheLock` 方法和預設值）只能是 `None`（表示項目永不過期），或介於 1 到 `MAX_TTL`（2**31 - 1，約 68 年）之間的秒數，型別可以是 `int` 或整數秒的 `datetime.timedelta`（`timedelta(minutes=5)` 會存成 `300`）。這些檢查都在存取後端之前進行：

- 零、負值與更大的值會拋出 `TTLValueError`。底層儲存對 `0` 的解讀各不相同：Memcached 把 exptime `0` 視為「永不過期」，Redis 拒絕 `EX 0`，而行程內的 dict 則會立即讓項目過期。
- `float`、`bool` 或其他型別會拋出 `TTLTypeError`。float 過去只在記憶體後端上有效，而 `True` 會被當成一秒。帶有小數秒的 `timedelta`（`timedelta(seconds=1.5)`）會拋出 `TTLValueError`，因為每個後端都以整秒計時。
- Memcached 無法儲存 2038-01-19 之後的過期時間（它的 exptime 是 signed 32 位元時間戳），因此 Memcached 後端遇到超過這個時間點的 `ttl` 會拋出 `TTLValueError`，而不是接受一筆會立即被丟棄的寫入。

這兩個類別都繼承自 `InvalidTTLError`（它是 `CacheXError` 的子類別），無論 `ttl` 傳給哪裡，只要無效就會拋出：後端、`CacheManager`、`CacheLock`、`@cached` 與 `@cache`（`ttl` 和 `stale_ttl`）。捕捉 `InvalidTTLError` 就能處理所有情況。`TTLTypeError` 同時也是 `TypeError`，`TTLValueError` 同時也是 `ValueError`，也就是 0.5.1 之前後端、`CacheManager` 與 `CacheLock` 拋出的例外，因此既有的 `except TypeError` 或 `except ValueError` 仍然有效，包在 `@cache` 外的 `except CacheXError` 也一樣：

```python
from fastapi_cachex import InvalidTTLError


try:
    await manager.set("report", data, ttl=user_supplied_ttl)
except InvalidTTLError as e:
    raise HTTPException(422, detail=str(e)) from e
```

第三方後端應在其 `set` 中呼叫 `fastapi_cachex.backends.base.validate_ttl(ttl)` 並儲存它回傳的 `int`，以遵循相同規則並接受 `timedelta`；並在 `increment` 中呼叫 `validate_delta(delta)`。（`@cache(ttl=0)` 是另一回事：它會送出 `max-age=0`，且絕不會把 `0` 傳給後端；見 [HTTP 快取](HTTP_CACHING.md)。）

它的 `get` 必須回傳 `set` 收到的 `CacheEntry` 的每一個欄位，而不只是 `fingerprint` 與 `content`：`tags` 讓值在 `invalidate_tags()` 之後成為未命中，`stale_at` 讓 `stale_ttl` 的值在超過 `ttl` 後對一般的 `get()` 成為未命中，`media_type`、`status_code` 與 `headers` 則用來重播快取的回應。少存一個欄位的後端仍可運作，但會在沒有任何錯誤的情況下回傳已失效或過期（stale）的值（#579）。最簡單的做法是把整個項目存成一筆資料；`CacheEntry` 是只含一般值的凍結 dataclass。

各後端如何儲存項目，請見[快取流程](CACHE_FLOW.md#backend-storage-formats)；類別本身請見 [API 參考](https://fastapi-cachex.readthedocs.io/en/stable/api/backends/)（英文）。
