import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from textwrap import dedent

SCRIPT = Path(__file__).resolve().parents[1] / "varsnake.py"


class VarSnakeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.clang = shutil.which(os.environ.get("VARSNAKE_CLANG", "clang++"))
        if cls.clang is None:
            raise RuntimeError("Install clang++ or set VARSNAKE_CLANG to its path.")

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)
        self.source = self.work / "input.cpp"

    def convert(self, source, *options):
        self.source.write_bytes(dedent(source).encode())
        result = self.run_cli("-o", "-", *options)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def run_cli(self, *options):
        return subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                str(self.source),
                "--clang",
                self.clang,
                *options,
            ],
            cwd=SCRIPT.parent,
            capture_output=True,
            text=True,
            check=False,
        )

    def assert_compiles(self, source):
        result = subprocess.run(
            [
                self.clang,
                "-std=c++20",
                "-I",
                str(self.work),
                "-x",
                "c++",
                "-fsyntax-only",
                "-",
            ],
            input=source,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_issue_four_keeps_comparator_name(self):
        source = dedent("""\
            template<class T> struct greater {};
            namespace __gnu_pbds {
                template<class Key, class Compare> struct priority_queue { int size = 0; };
            }
            using pii = int;
            int main() {
                __gnu_pbds::priority_queue<pii,greater <pii> > que;
                return que.size;
            }
            """)
        output = self.convert(source)
        self.assertIn("priority_queue<pii,greater <pii> > __;", output)
        self.assertIn("return __._;", output)
        self.assert_compiles(output)
        output = self.convert(source, "--aliases")
        self.assertIn("priority_queue<__,greater <__> > ___;", output)
        self.assert_compiles(output)

    def test_template_and_return_type_references_to_distinct_aliases(self):
        output = self.convert(
            """\
            #include <functional>
            #include <vector>
            using pii = std::pair<int, int>;
            namespace other { typedef int pii; pii number() { return 2; } }
            pii first(std::vector<pii> items) { return items.front(); }
            int main() {
                // Both aliases are named pii; this comment stays as written.
                /* 中文 */\tstd::greater<pii> compare;
                return compare(first({{2, 1}}), {1, 2}) ? other::number() - 2 : 1;
            }
            """,
            "--aliases",
        )
        self.assertIn("using _ = std::pair<int, int>;", output)
        self.assertIn("namespace other { typedef int __; __ number()", output)
        self.assertIn("_ first(std::vector<_> ___)", output)
        self.assertIn("/* 中文 */\tstd::greater<_> ____;", output)
        self.assertIn(
            "// Both aliases are named pii; this comment stays as written.", output
        )
        self.assert_compiles(output)

    def test_macro_arguments_and_unavailable_source_locations_stay_intact(self):
        (self.work / "project.hpp").write_text(
            "external_type external();\n", encoding="utf-8"
        )
        output = self.convert(
            """\
            using external_type = int;
            #include "project.hpp"
            #define BOTH(T) T{}, #T
            using stringified = int;
            using ordinary = int;
            ordinary local() { return 0; }
            int main() { return (BOTH(stringified))[0] == 's' ? local() : 1; }
            """,
            "--aliases",
        )
        self.assertIn("using external_type = int;", output)
        self.assertIn("using stringified = int;", output)
        self.assertIn("(BOTH(stringified))", output)
        self.assertIn("using _ = int;", output)
        self.assertIn("_ local() { return 0; }", output)
        self.assert_compiles(output)

    def test_overloads_get_one_name_and_members_update_at_accesses(self):
        output = self.convert(
            """\
            struct Item { int value; int get() const { return value; } };
            int read(Item item) { return item.value; }
            int read(int item) { return item; }
            int main() { Item item{1}; return read(item) - read(item.get()); }
            """,
            "--functions",
        )
        self.assertIn("struct Item { int _; int get() const { return _; } };", output)
        self.assertIn("int __(Item ___) { return ___._; }", output)
        self.assertIn("int __(int ____) { return ____; }", output)
        self.assertIn("return __(_____) - __(_____.get());", output)
        self.assert_compiles(output)

    def test_fields_are_renamed_with_implicit_and_defaulted_assignment(self):
        output = self.convert(
            """\
            struct Point { double x, y; };
            struct Circle { double x, y, radius; };
            struct Defaulted {
                int value;
                Defaulted& operator=(const Defaulted&) = default;
            };
            struct Custom {
                int value;
                constexpr Custom& operator=(const Custom& other) {
                    value = other.value;
                    return *this;
                }
            };
            constexpr bool check() {
                Point point{};
                point = {1, 2};
                Circle circle{};
                circle = {point.x, point.y, 5};
                Defaulted first{0}, second{6};
                first = second;
                Custom left{0}, right{7};
                left = right;
                return circle.x + circle.y + circle.radius + first.value + left.value == 21;
            }
            static_assert(check());
            """
        )
        self.assertIn("struct Point { double _, __; };", output)
        self.assertIn("struct Circle { double ___, ____, _____; };", output)
        self.assertIn("int ______;\n    Defaulted& operator=", output)
        self.assertIn("_______ = ________._______;", output)
        self.assert_compiles(output)

    def test_constructor_initializers_rename_fields_and_same_named_variables(self):
        output = self.convert(
            """\
            constexpr int n = 4;
            struct Buffer {
                int value;
                constexpr Buffer(int v = 0) : value(v) {}
            };
            struct Tree {
                int n = 2;
                Buffer t;
                constexpr Tree() {}
                constexpr Tree(int n) : n /* field */ (n), t{n + 1} {}
                constexpr Tree(int n, int extra) : n{n}, t(n + extra) {}
            };
            struct Op { int t; };
            static_assert(Tree(n).n + Tree(n).t.value + Op{n}.t == 13);
            static_assert(Tree(n, 2).t.value + Tree().n + Tree().t.value == 8);
            """
        )
        self.assertIn("constexpr int _ = 4;", output)
        self.assertIn(": ____ /* field */ (______), _____{______ + 1}", output)
        self.assertIn(": ____{_______}, _____(_______ + ________)", output)
        self.assertIn("struct Op { int _________; };", output)
        self.assert_compiles(output)

    def test_constructor_initializers_keep_members_expanded_from_macros(self):
        (self.work / "project.hpp").write_text(
            "#define count added{7}, count\n", encoding="utf-8"
        )
        output = self.convert(
            """\
            struct Counter {
                int count, added, safe;
                constexpr Counter(int value);
                constexpr int sum() const { return count + added + safe; }
            };
            #include "project.hpp"
            constexpr Counter::Counter(int value) : count(value), safe(value) {}
            static_assert(Counter(3).sum() == 13);
            """
        )
        self.assertIn("int count, added, _;", output)
        self.assertIn(": count(___), _(___)", output)
        self.assert_compiles(output)

    def test_aggregate_bindings_and_fields_can_be_renamed_independently(self):
        output = self.convert(
            """\
            struct Pair { int left, right; };
            constexpr int check(Pair pair) {
                auto [left, other] = pair;
                return pair.left + pair.right + left + other;
            }
            static_assert(check({1, 2}) == 6);
            """
        )
        self.assertIn("struct Pair { int _, __; };", output)
        self.assertIn("auto [____, _____] = ___;", output)
        self.assert_compiles(output)

    def test_header_paths_and_unrelated_member_uses_do_not_block_renames(self):
        (self.work / "project.hpp").write_text(
            "struct Foreign { int size; constexpr int first() const { return 5; } };\n",
            encoding="utf-8",
        )
        output = self.convert(
            """\
            #include <stddef.h>
            #include "project.hpp"
            struct Local { int size; };
            constexpr int check() {
                int h = 1, first = 2;
                return Local{3}.size + Foreign{4}.size + Foreign{}.first() + h + first;
            }
            static_assert(check() == 15);
            """
        )
        self.assertIn("#include <stddef.h>", output)
        self.assertIn("struct Local { int _; };", output)
        self.assertIn("int __ = 1, ___ = 2;", output)
        self.assertIn("Local{3}._ + Foreign{4}.size + Foreign{}.first()", output)
        self.assert_compiles(output)

    def test_unrelated_instantiation_does_not_hide_dependent_member_use(self):
        (self.work / "project.hpp").write_text(
            "struct Foreign { int size; };\n", encoding="utf-8"
        )
        output = self.convert(
            """\
            #include "project.hpp"
            struct Local { int size; };
            template<class T> constexpr int measure(T value) { return value.size; }
            static_assert(measure(Local{1}) + measure(Foreign{2}) == 3);
            """
        )
        self.assertIn("struct Local { int size; };", output)
        self.assertIn(".size; }", output)
        self.assert_compiles(output)

    def test_lambda_captures_and_nested_shadowing(self):
        output = self.convert(
            """\
            struct Score {
                int member;
                constexpr int run(int base) const {
                    int delta = 2;
                    auto first = [this, base, &delta, twice = delta * 2, &alias{delta},
                                  spare(3)](int arg) mutable {
                        int subtotal = base + member + arg;
                        auto nested = [&, twice = twice + alias] {
                            return subtotal + twice + delta;
                        };
                        return nested();
                    };
                    auto copied = [*this] { return this->member; };
                    auto implicit = [=] { return base; };
                    return first(1) + copied() + implicit();
                }
            };
            static_assert(Score{3}.run(5) == 25);
            """
        )
        self.assertIn("[this, __, &___, _____ = ___ * 2, &______{___},", output)
        self.assertIn("_______(3)](int ________) mutable", output)
        self.assertIn("[&, ___________ = _____ + ______]", output)
        self.assertIn("return _________ + ___________ + ___;", output)
        self.assertIn("[*this] { return this->_; }", output)
        self.assertIn("[=] { return __; }", output)
        self.assert_compiles(output)

    def test_generic_lambda_parameter_packs(self):
        output = self.convert(
            """\
            constexpr auto sum = [](auto... input) {
                return [input..., ...copies = input, &...refs = input]<class T>(T extra) {
                    return sizeof...(copies) + sizeof...(input)
                        + ((input + copies + refs + extra) + ... + 0);
                }(2);
            };
            static_assert(sum(1, 3) == 20);
            static_assert(sum() == 0);
            """,
            "--functions",
        )
        self.assertIn("constexpr auto _ = [](auto... __)", output)
        self.assertIn("[__..., ...___ = __, &...____ = __]<class T>(T _____)", output)
        self.assertIn("sizeof...(___) + sizeof...(__)", output)
        self.assertIn("((__ + ___ + ____ + _____) + ... + 0)", output)
        self.assert_compiles(output)

    def test_macro_references_preserve_affected_lambda_captures(self):
        output = self.convert(
            """\
            #define CAPTURE cap ## ture
            #define SPELL(value) value
            int main() {
                int source = 2;
                auto first = [capture = source, safe{source}] { return CAPTURE + safe; };
                auto second = [SPELL(macro_name) = source] { return macro_name; };
                return first() + second() - 6;
            }
            """
        )
        self.assertIn("[capture = _, ___{_}] { return CAPTURE + ___; }", output)
        self.assertIn("[SPELL(macro_name) = _] { return macro_name; }", output)
        self.assert_compiles(output)

    def test_record_names_update_declarations_and_references(self):
        source = """\
            namespace api {
                struct Base;
                struct Base {
                    constexpr Base();
                    constexpr virtual ~Base();
                    constexpr virtual int read() const { return 1; }
                };
                constexpr Base::Base() = default;
                constexpr Base::~Base() {}
                class Derived : public Base {
                public:
                    struct Nested {};
                    constexpr Derived() : Base() {}
                    constexpr ~Derived() override {}
                    constexpr int read() const override { return 2; }
                };
            }
            using api::Derived;
            using Alias = Derived;
            constexpr int check() {
                Alias value;
                Derived::Nested nested;
                api::Base const& base = static_cast<api::Base const&>(value);
                return base.read();
            }
            static_assert(check() == 2);
            void destroy(Derived* ptr) { ptr->Derived::~Derived(); }
            """
        default = self.convert(source)
        self.assertIn("class Derived : public Base", default)
        self.assertIn("->Derived::~Derived();", default)
        output = self.convert(source, "--types", "--aliases", "--functions")
        self.assertIn("struct _;", output)
        self.assertIn("constexpr _::_() = default;", output)
        self.assertIn("constexpr _::~_() {}", output)
        self.assertIn("class __ : public _", output)
        self.assertIn("constexpr __() : _() {}", output)
        self.assertIn("int read() const override", output)
        self.assertIn("using api::__;", output)
        self.assertIn("using ____ = __;", output)
        self.assertIn("__::___", output)
        self.assertIn("static_cast<api::_ const&>", output)
        self.assertIn("->__::~__();", output)
        self.assert_compiles(output)

    def test_class_template_specializations_and_dependent_type_names(self):
        output = self.convert(
            """\
            template<class T> struct Box;
            template<class T> struct Box {
                using Item = T;
                constexpr Box();
                T get() const { return {}; }
            };
            template<class T> constexpr Box<T>::Box() = default;
            template<class T> struct Box<T*> { using Item = T; };
            template<> struct Box<int> { using Item = int; };
            template struct Box<double>;
            template<class T> using Alias = typename T::template Rebind<Box<T>>;
            static_assert(sizeof(Box<int>::Item) == sizeof(int));
            static_assert(sizeof(Box<long*>::Item) == sizeof(long));
            """,
            "--types",
        )
        self.assertIn("template<class T> struct _;", output)
        self.assertIn("template<class T> constexpr _<T>::_() = default;", output)
        self.assertIn("template<class T> struct _<T*>", output)
        self.assertIn("template<> struct _<int>", output)
        self.assertIn("template struct _<double>;", output)
        self.assertIn("typename T::template Rebind<_<T>>", output)
        self.assert_compiles(output)

    def test_record_names_skip_macros_headers_and_other_uses_of_the_name(self):
        (self.work / "project.hpp").write_text(
            "namespace header { struct External {}; }\n"
            "#define EXTERNAL_MACRO Hidden ## Type\n"
            "#define __() int\n"
            "constexpr int _ = 1;\n",
            encoding="utf-8",
        )
        output = self.convert(
            """\
            #include "project.hpp"
            struct External {};
            struct HiddenType {};
            struct Collision {};
            struct inactive {};
            struct deprecated {};
            struct final {};
            struct Plain final { Plain() {} };
            [[deprecated]] void unused();
            #if 0
            inactive example;
            #endif
            static_assert(sizeof(EXTERNAL_MACRO) == sizeof(header::External));
            int main() {
                auto evaluate = [Collision = 1] { return Collision; };
                return evaluate() + sizeof(Plain) - 2;
            }
            """,
            "--types",
        )
        for name in (
            "External",
            "HiddenType",
            "Collision",
            "inactive",
            "deprecated",
            "final",
        ):
            self.assertIn(f"struct {name} {{}};", output)
        self.assertIn("[[deprecated]] void unused();", output)
        self.assertIn("struct ___ final { ___() {} };", output)
        self.assertIn("sizeof(___)", output)
        self.assert_compiles(output)

    def test_record_names_leave_module_declarations_intact(self):
        output = self.convert(
            """\
            export module Shared;
            export struct Shared {};
            export struct Local : Shared {};
            """,
            "--types",
        )
        self.assertIn("export module Shared;", output)
        self.assertIn("export struct Shared {};", output)
        self.assertIn("export struct _ : Shared {};", output)
        self.assert_compiles(output)

    def test_random_order_with_and_without_seed(self):
        source = "int main() { int one = 1, two = 2, three = 3; return one + two - three; }\n"
        first = self.convert(source, "--order", "random", "--seed", "42")
        self.assertEqual(
            first, self.convert(source, "--order", "random", "--seed", "42")
        )
        self.assert_compiles(first)
        self.assert_compiles(self.convert(source, "--order", "random"))

    def test_invalid_source_leaves_existing_output_alone(self):
        self.source.write_text("int main( {\n", encoding="utf-8")
        output = self.work / "output.cpp"
        output.write_bytes(b"existing output\n")
        result = self.run_cli("-o", str(output))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("error:", result.stderr)
        self.assertEqual(output.read_bytes(), b"existing output\n")


if __name__ == "__main__":
    unittest.main()
