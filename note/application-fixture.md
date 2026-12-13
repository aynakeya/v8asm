# 完整应用 fixture：Taskboard

这是一个可运行的内存任务管理 CLI，不是把互不相关的语法片段拼成一个文件。
核心源码在 `tests/application_fixture/taskboard.js`，376 行；命令行入口为同目录的
`taskboard.cjs`。支持新增任务、修改、完成、筛选、撤销、事务和审计事件。
所有场景使用固定输入，不访问网络、磁盘业务数据、时钟或随机数。

这组样例用于发现能力缺口，不是已经全绿的兼容性承诺。小型语义门禁仍在
`tests/semantic_fixtures/`；完整应用诊断按需运行，不加入每次修改的默认测试。

## 直接使用

在项目根目录运行，多个参数就是同一块任务板上依次执行的命令：

```bash
node tests/application_fixture/taskboard.cjs \
  'add "repair parser" --priority=3 --tags=v8,js' \
  'add "review scopes"' 'done T1' 'list --open'

# 不传参数时运行新增、更新、查询和撤销示例。
node tests/application_fixture/taskboard.cjs

# 独立运行高级场景。
node tests/application_fixture/taskboard.cjs --case async
```

任务存放在本次进程的内存中，不在两次调用间持久化。输出 JSON 同时包含业务结果、
错误结果和副作用顺序。事务失败恢复任务内容；revision 和 audit 是保留的审计历史，
不会随撤销倒退。

## 场景

| 场景 | 组合覆盖 |
| --- | --- |
| `parser` | 正则、matchAll、数组解构、rest、默认值、模板字符串、`??=`、`||=` |
| `workflow` | Map/Set/WeakMap、Symbol、闭包、getter、默认参数、对象/数组 spread、字符串 switch、回调、可选调用、撤销 |
| `transactions` | 嵌套闭包、监听器注销、try/catch/finally、catch 解构、异常回滚和副作用次序 |
| `selection` | 标签循环、跨层 break/continue、嵌套解构、每轮 let 捕获 |
| `plugins` | Proxy/Reflect、自有属性描述符、不可枚举属性、对象 rest、Symbol 键、ToPrimitive、可选链、逻辑赋值 |
| `iterators` | 自定义 iterator、next/return、continue/break/throw、IteratorClose 和 finally |
| `classes` | 构造器、静态方法、getter/setter、解构参数、方法 receiver 和严格模式异常 |
| `advanced_classes` | extends/super、私有字段、私有品牌检查、实例/静态字段、static block、计算方法名、箭头函数捕获 this |
| `generators` | yield/yield*、next(value)、return、throw、catch/finally、提前关闭 |
| `async` | await、并发 Promise 完成/拒绝、allSettled、async generator、for-await-of 提前关闭 |
| `codec` | BigInt、数值分隔符、TypedArray/DataView、tagged template、数组空洞、负零、NaN、Infinity |

暂不覆盖 ES module 链接、dynamic import、eval/with、真实 I/O 和浏览器 DOM。
这些需要不同的宿主契约，不用当前 vm.Script 样例冒充覆盖。

## 完整诊断

```bash
uv run python tests/run_application_fixture.py
```

默认使用 PATH 中的 Node，以 `--no-lazy` 编译源码为 cache，然后通过 Python
disassembler/decompiler 恢复，再分别执行源码和恢复结果。可用 `--node` 选择实际
编译和执行的 runtime，`--snapshot-blob` 指定匹配 snapshot，`--out` 指定产物目录。
不下载 runtime，不构建 V8，不使用旧 v8asm 的文本输出作为正确性标准。

默认产物在已忽略的 `tests/decomp_rounds/out/taskboard/`：

- `taskboard.jsc`：本次 runtime 真正生成的 cache；
- `taskboard.disasm.json`：完整对象图、bytecode 和 profile/snapshot 元数据；
- `taskboard.decompiled.js`：完整反编译结果，包含辅助 runtime；
- `<场景>.isolated.js`：从同一对象图恢复出的完整相关函数树及入口；
- `report.json`：实际 Node/Electron/V8 版本、源码/cache SHA-256、编译参数、
  snapshot 路径和解析元数据、WARNING、语法检查、逐场景结果与第一个差异路径。

完整文件存在语法错误时，所有完整应用场景都会失败。为继续定位其他问题，诊断器
另外从 bytecode 元数据恢复指定子系统的函数树，包括其全部嵌套函数；不改写恢复
结果、不删除未实现指令。子系统只排除不相关的顶层函数，不能证明整个文件可执行。
`summary.passed` 与 `summary.isolated_passed` 分开统计，后者绝不能抵消前者的失败。

退出码只有在全部完整场景等价、没有 WARNING 和管线错误时才为 0。源码本身抛错、
双方都抛相同错误、Promise 不完成、进程超时，都不会记为通过。

观察器在 vm 的 microtask 队列排空后读取结果；标记 BigInt、undefined、负零和
非有限数值，避免普通 JSON 丢失这些差异。数组空洞由场景显式检查索引是否存在。
vm 执行限时 2 秒，Python 子进程限时 8 秒，串行运行。
该 vm 只用于自写 fixture 和恢复代码的验证，不是运行不可信应用的安全沙箱。

## 跨版本实测

2026-12-13 在 Linux x64 上运行。每行由同一运行时编译样例、执行源码和执行恢复代码。
每份缓存都解析出 65 个 BytecodeArray，完整文件通过语法检查，没有 WARNING。

| 运行时 | 实际 V8 | tagged 字节 | 快照 | 完整 / 隔离 |
| --- | --- | ---: | --- | --- |
| Node 18.20.8 | `10.2.154.26-node.39` | 8 | 内嵌，旧格式 | 11/11，11/11 |
| Node 20.20.2 | `11.3.244.8-node.38` | 8 | 内嵌，旧格式 | 11/11，11/11 |
| Node 22.17.0 | `12.4.254.21-node.26` | 8 | 内嵌，RO `0xf23585ad` | 11/11，11/11 |
| Node 24.7.0 | `13.6.233.10-node.26` | 8 | 内嵌，RO `0xd31c4342` | 11/11，11/11 |
| Electron 35.7.5 | `13.4.114.21-electron.0` | 4 | context，RO `0x4e6b3214` | 11/11，11/11 |

### Node

```bash
NODE="$HOME/.nvm/versions/node/v22.17.0/bin/node"
uv run python tests/run_application_fixture.py \
  --node "$NODE" --snapshot-blob "$NODE" \
  --out tests/decomp_rounds/out/taskboard-node-22.17.0
```

`--node` 指定会执行的可信运行时。`--snapshot-blob` 是离线解析器只读映射的文件。
切换 Node 时两个参数都要换。旧格式没有 RO checksum，使用完整 Node 版本、已校准的
页起点与快照区 SHA-256，具体限制见[生成资产](generated-assets.md)。

不传快照可分离只读引用带来的差异。例如 Node 18、20 的无快照对照分别是 6/11、3/11，
未解析的 `size`、`status` 和单字符分隔符会直接影响运行结果。

### Electron

```bash
ELECTRON_DIR=/home/aynakeya/workspace/tmp/v8test/electron-cache/v35.7.5-linux-x64
ELECTRON_RUN_AS_NODE=1 uv run python tests/run_application_fixture.py \
  --node "$ELECTRON_DIR/electron" \
  --snapshot-blob "$ELECTRON_DIR/v8_context_snapshot.bin" \
  --out tests/decomp_rounds/out/taskboard-electron-35.7.5
```

该发行版的 `snapshot_blob.bin` 校验和是 `0xa151feb8`，与缓存不符。文件名、发行版
相同都不足以证明可以互换。其他应用请按各自缓存选择快照。

## 如何使用结果

先看 `report.json` 中首个差异路径，按涉及的语言行为缩小到[语义样例](semantic-fixtures.md)。
例如 `iterators` 检查提前退出与关闭次序，`advanced_classes` 检查实例、私有字段和
派生构造器，`codec` 检查模板对象与大整数。必要时保留显式控制流，不能用删掉异常
路径或替换返回值的方式通过比较。

`tests/test_application_fixture.py` 只验证原始应用与观察器契约。反编译的完整行为
由上面的命令验证，结果只覆盖列出的场景与运行时组合。
