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
