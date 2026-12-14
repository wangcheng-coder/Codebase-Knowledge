# Codebase Knowledge

这个项目把代码库变成可核对的结构：文件、类型、方法和关系。它不把整个仓库向量化后来回答问题。

## 0.1.0 能做什么

- 用 `javalang` 解析 Java 源码，记录类、接口、枚举、record、方法、字段、构造器和枚举常量。record 的组件记成带 `component: true` 的字段。解析失败会记入问题列表，不会编造符号。
- Python 文件只记录 `@dataclass` 类体里的标注字段。`frozen=True` 写成字面量时字段标成冻结，否则是 `frozen: false`。普通类、方法、`ClassVar` 和 `InitVar` 不会被记成字段。语法错误不编造符号。
- 可以按符号类型查询，并生成只包含已解析符号的模块大纲。
- 可以按符号名的前缀查询。前缀按源码大小写比较，只返回已经解析到的符号。空前缀或不是标识符时拒绝。
- Java 方法会记下源码里的 `@Override` 和 `@Deprecated`。没写就是 false。语法错误的文件不补这两个标记。
- 可以按 import 条数从多到少列出已解析的 Java 文件。一条 import 算一条，通配符也只算一行。解析失败的文件不列入。
- 可以按源码行数从多到少列出已经解析的文件。解析失败或跳过的文件不计入，也不写成 0。
- 可以列出没有调用边指向的方法。`类型.方法` 和没有限定名的方法名都算被调用。别的类型上的同名调用不算。语法错误的文件不补方法。
- 可以只列出没有调用边指向的 private 方法。公开方法和没写 private 的方法不算。语法错误的文件不补方法。
- 可以列出出现在两个及以上已解析类型上的同名方法。同一类型里的重载只算一次。语法错误的文件不补方法。
- 可以提示已解析 Java 包之间的 import 环。索引里没有的包、没写 package 的文件和解析失败的文件不参与。这是提示，不是类型继承环。
- 识别类、接口、方法，以及 Spring 常见注解对应的角色。
- `extends` 和 `implements` 标为 `exact`。同一文件里，没有其他限定名、且方法名只对应一个已解析类型的调用，记成 `类型.方法` 的 exact 边。带其他限定名、对不上或重名的调用仍是 `inferred`。
- 按任务文本挑选相关类型，生成带文件和行号的上下文。
- 问答只引用索引。索引里没有的类型会明确说不知道。

## 限制

- 没有类型绑定。exact 只表示这个调用的方法名能在同一文件里对上，不表示参数或接收者已经核对过。
- 只解析调用方提交的 Java、Python 和 Mapper XML 文本，不克隆远程仓库。
- 没有图形界面。关系通过 API 返回。

## 本地运行

```bash
python -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"
pytest
uvicorn codebase_knowledge.api:app --reload
```

`POST /api/scans` 接收相对路径和源码。`..` 会被拒绝。

## 许可证

Apache-2.0。

## 语言和 Spring AI

默认语言是中文。请求带 `Accept-Language: en` 或 `?lang=en` 时，错误信息和工具说明返回英文。源码、SQL、日志原文不翻译。

Spring AI 不内嵌在本服务里。把 `spring-ai/pom-snippet.xml` 的 `spring-ai-starter-mcp-client` 加到 Spring AI 应用，连接配置由 `spring-ai/application-mcp.yml` 指向 Nacos，地址写在 `nacos/spring-mcp.yaml`。端点默认是 `/mcp`。本仓库的测试覆盖 MCP 的 initialize、tools/list 和 tools/call，不编译 Java。

## 配置

服务地址不写进镜像。设置 `NACOS_SERVER` 后，进程启动时读取 Nacos 中的服务配置，默认 dataId 见 `nacos/service.properties`。没有 Nacos 时使用 `APP_HOST`、`APP_PORT`、`APP_DATABASE` 和 `APP_LOCALE`。

Spring AI 的 MCP 地址放在 Nacos 的 `nacos/spring-mcp.yaml`。`spring-ai/application-mcp.yml` 只指向 Nacos，不写服务地址。

## 镜像

```bash
docker build -t codebase-knowledge:local .
```

`main` 分支的 `.github/workflows/image.yml` 会把镜像推到 `ghcr.io/wangcheng-coder/codebase-knowledge`。

## 页面

打开服务根路径 `/`。五个项目使用同一套版式：顶栏、左右两栏、中英文切换。页面只调用本服务已有的接口。
