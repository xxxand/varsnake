# varsnake

把单个 C++ 源文件里的变量改成不同长度的下划线，也可以选择改自定义函数、结构体和类名、类型别名。Clang 负责分析源码，`varsnake` 只替换可安全编辑的标识符。

## 网页版

打开 [varsnake](https://xxxand.github.io/varsnake/)，粘贴代码或选择 UTF-8 文件，选好命名顺序后点击「重命名」。可以复制或下载结果。第一次转换需要下载运行时；源码始终在浏览器里处理。

网页版按 C++20 解析，使用浏览器版 Clang 提供的标准库头文件。依赖本地项目头文件、GNU PBDS 或 `<bits/stdc++.h>` 的代码请使用带对应头文件的命令行环境。

## 命令行版

需要 Python 3.10+ 和 `clang++`，输入为 UTF-8 C++ 源码。

```bash
# 按声明出现的顺序分配下划线，生成 main_varsnake.cpp
python varsnake.py main.cpp

# 随机分配长度；相同源码、编译环境和种子会得到相同结果
python varsnake.py main.cpp --order random --seed 42

# 指定输出位置，或用 - 输出到标准输出
python varsnake.py main.cpp -o renamed.cpp
python varsnake.py main.cpp -o -

# 可独立开启函数、结构体和类名、类型别名改名
python varsnake.py main.cpp --functions --types --aliases
```

可用 `--std` 选择 C++ 标准（默认 `c++20`），用 `--clang` 指定 Clang 可执行文件。工具不会覆盖输入文件；源文件解析失败时不生成转换结果。

## 改名规则

- 支持局部变量、参数、全局变量、成员和结构化绑定。不同作用域的同名变量各自获得一个名字；同一变量的声明与引用使用同一个名字。
- 支持 lambda 的显式捕获、默认捕获和初始化捕获，按作用域同步改名捕获变量、参数及其引用，适用于嵌套 lambda、泛型 lambda 和捕获包。`this`、`*this` 及默认捕获符号保持原样。
- 从 `_` 开始分配不同长度，避开源码里已有的纯下划线标识符。乱序模式用同一组长度打乱分配；不填种子时每次随机。
- `--functions` 增加当前文件定义的自由函数和静态成员函数。同名重载共用一个新名字；无法完整修改时整组保留。保留 `main`、运算符和非静态成员函数。
- `--types` 增加当前文件定义的 `struct` 和 `class`，同步更新前向声明、构造和析构函数、继承列表、类型导入和模板中的用法。同名类型共用一个新名字；如果同一拼写还出现在宏展开、头文件、非活跃分支或其他种类的声明中，则保留原名。
- `--aliases` 增加 `using` 和 `typedef` 类型别名。支持定位 `ll value`、`std::vector<pii>`、`std::greater<pii>` 和 `pii f()` 里的别名引用；还有同名用法无法确认时，保留别名。这个选项会让 Clang 额外分析一份临时源码副本。
- 注释、字面量和预处理指令保持原样。`using ns::name;` 形式的类型导入随 `--types` 更新。宏展开、间接引用或无法定位的用法会使受影响的标识符保留。转换面向单个翻译单元，不用于重命名多文件接口。
- **纯下划线命名有可移植性限制。** C++ 保留含 `__` 的标识符，也保留全局命名空间中以 `_` 开头的标识符。请在目标编译环境中验证结果。

## 构建与部署网页

GitHub 仓库的 **Settings → Pages → Build and deployment** 选择 **GitHub Actions**；推送到 `main` 时，工作流会将生成的 `_site/` 发布到 Pages。

本地构建需要 Bash、curl、tar、gzip、Node.js/npm、Clang 21 和 `wasm-ld` 21。工具版本带后缀时可用 `CLANG=clang-21 WASM_LD=wasm-ld-21` 指定。

```bash
bash build-site.sh
python -m http.server --directory _site 8000
```

浏览器运行时使用 [wasm-clang-runtime](https://github.com/cppstudio-io/wasm-clang-runtime) 和 [Pyodide](https://github.com/pyodide/pyodide)，构建时下载指定版本并将运行时与站点一同部署。

## 测试

运行 `python -m unittest discover -s tests -v`。测试需要 `clang++`；也可以通过 `VARSNAKE_CLANG` 指定路径。Pages 工作流在构建前会运行这组测试。

## 许可

本项目采用 [MIT + No Capture License (MITNC-1.1)](LICENSE)，作者 jxxyyy。
