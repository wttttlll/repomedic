"""OpenAI 兼容 Function Calling 的工具 Schema。"""

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "列出当前工作区根目录中的文件和文件夹",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_tree",
            "description": (
                "递归列出当前工作区目录树，自动忽略 .git、虚拟环境、"
                "缓存和构建产物。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "相对目录，默认 .",
                    },
                    "max_depth": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 8,
                    },
                    "max_entries": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 2000,
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": (
                "分页读取当前工作区内的 UTF-8 文本文件，返回行号和截断信息。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "相对于工作区根目录的路径",
                    },
                    "start_line": {
                        "type": "integer",
                        "minimum": 1,
                    },
                    "end_line": {
                        "type": "integer",
                        "minimum": 1,
                    },
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_code",
            "description": (
                "在当前工作区源码中搜索关键词，返回路径、行号、匹配行。"
                "自动忽略 .git、虚拟环境、缓存和敏感文件。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "path": {"type": "string"},
                    "max_results": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 200,
                    },
                    "case_sensitive": {"type": "boolean"},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "show_diff",
            "description": "展示当前隔离工作区相对 base commit 的真实差异。",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "apply_patch",
            "description": (
                "把多文件 Unified Diff 作为一次 PatchSet 事务应用到隔离工作区。"
                "禁止修改测试文件、测试配置和敏感文件。"
                "应用后由 Runtime 自动执行目标测试和回归测试。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "diff": {
                        "type": "string",
                        "description": "完整 Unified Diff 文本",
                    }
                },
                "required": ["diff"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_tests",
            "description": (
                "运行当前 Run 配置的目标测试或回归测试。"
                "不接受任意命令或 pytest 选项。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "suite": {
                        "type": "string",
                        "enum": ["target", "regression"],
                    }
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": (
                "旧版单文件写入工具，仅用于兼容模式。"
                "当前工作区 PatchSet 模式优先使用 apply_patch。"
                "不能修改测试文件和其他受保护文件。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "相对于工作区根目录的路径",
                    },
                    "content": {
                        "type": "string",
                        "description": "修改后的完整文件内容",
                    },
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
        }
    },
    {
        "type": "function",
        "function": {
            "name": "delegate_test_analysis",
            "description": (
                "将代码测试分析任务委派给独立的 Test Analyst "
                "子 Agent。子 Agent 具有独立上下文，"
                "只能读取代码和运行测试，不能修改文件。"
                "适用于分析测试失败、定位 Bug、"
                "检查测试覆盖情况。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "task": {
                        "type": "string",
                        "description": (
                            "交给子 Agent 的具体任务，"
                            "例如：运行测试并分析 calc.py 的问题"
                        ),
                    }
                },
                "required": ["task"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_ppt_template",
            "description": "列出或检查 templates/ppt 中的 PPTX 模板，返回页数和版式名称。",
            "parameters": {
                "type": "object",
                "properties": {
                    "template": {
                        "type": "string",
                        "description": "模板文件名，如 company.pptx；省略时列出模板"
                    }
                },
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "generate_ppt",
            "description": "创建高质量可编辑 PPTX，可用自定义模板、版式、图表和预览。",
            "parameters": {
                "type": "object",
                "properties": {
                    "filename": {
                        "type": "string",
                        "description": "输出文件名，如 report.pptx"
                    },
                    "template": {
                        "type": "string",
                        "description": "可选的模板文件名"
                    },
                    "template_mode": {
                        "type": "string",
                        "enum": [
                                "replace",
                                "append",
                                "reference_fill"
                            ],
                            "description":
                                "reference_fill 使用固定底板和参考样式；replace 重建幻灯片；append 追加页面"
                    },
                    "palette": {
                        "type": "string",
                        "enum": ["ocean", "forest", "sunset", "minimal","academic_navy"]
                    },
                    "preview": {
                        "type": "boolean"
                    },
                    "slides": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 30,
                        "items": {
                            "type": "object",
                            "properties": {
                                "layout": {
                                    "type": "string",
                                    "enum": [
                                        "cover", "section", "bullets",
                                        "two_column", "cards", "quote",
                                        "chart", "timeline","outline","table",
                                        "auto","info_blocks","two_column",
                                        "cover","outline","cards",
                                    ]
                                },
                                "template_layout": {"type": "string"},
                                "title": {"type": "string"},
                                "subtitle": {"type": "string"},
                                "bullets": {
                                    "type": "array",
                                    "items": {"type": "string"}
                                },
                                "left": {
                                    "type": "array",
                                    "items": {"type": "string"}
                                },
                                "right": {
                                    "type": "array",
                                    "items": {"type": "string"}
                                },
                                "cards": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "title": {"type": "string"},
                                            "body": {"type": "string"},
                                            "table": {
                                                "type": "object",
                                                "properties": {
                                                    "headers": {
                                                        "type": "array",
                                                        "items": {"type": "string"}
                                                    },
                                                    "rows": {
                                                        "type": "array",
                                                        "items": {
                                                            "type": "array",
                                                            "items": {"type": "string"}
                                                        }
                                                    }
                                                },
                                                "required": ["headers", "rows"],
                                                "additionalProperties": False
                                            },
                                        }
                                    }
                                },
                                "quote": {"type": "string"},
                                "chart": {"type": "object"},
                                "events": {
                                    "type": "array",
                                    "items": {"type": "object"}
                                },
                            },
                            "required": ["title"],
                            "additionalProperties": False
                        }
                    }
                },
                "required": ["filename", "slides"],
                "additionalProperties": False
            }
        }
    },
]
def validate_tools(tools):
    names = set()

    for i, tool in enumerate(tools):
        if tool.get("type") != "function":
            raise ValueError(
                f"Invalid tool type at index {i}"
            )

        function = tool.get("function")

        if not isinstance(function, dict):
            raise ValueError(
                f"Missing function at index {i}"
            )

        name = function.get("name")

        if not name:
            raise ValueError(
                f"Missing tool name at index {i}"
            )

        if name in names:
            raise ValueError(
                f"Duplicate tool name: {name}"
            )

        names.add(name)


validate_tools(TOOLS)


def _configure_reference_fill_v4():
    entry = next(t["function"] for t in TOOLS
                 if t.get("type") == "function"
                 and t["function"].get("name") == "generate_ppt")
    props = entry["parameters"]["properties"]
    props.setdefault("template_mode", {"type":"string"})["enum"] = [
        "replace", "append", "reference_fill"]
    props.setdefault("palette", {"type":"string"})["enum"] = [
        "ocean", "forest", "sunset", "minimal", "academic_navy"]
    slide_props = props["slides"]["items"]["properties"]
    slide_props.setdefault("layout", {"type":"string"})["enum"] = [
        "auto", "cover", "outline", "section", "bullets",
        "two_column", "cards", "quote", "chart", "timeline", "table", "info_blocks"]
    slide_props["table"] = {
        "type":"object",
        "properties":{
            "headers":{"type":"array","items":{"type":"string"}},
            "rows":{"type":"array","items":{
                "type":"array","items":{"type":"string"}}}
        },"required":["headers","rows"],"additionalProperties":False}
    slide_props["blocks"] = {
        "type":"array","minItems":1,"maxItems":4,
        "items":{"type":"object","properties":{
            "title":{"type":"string"},
            "body":{"type":"string"},
            "bullets":{"type":"array","items":{"type":"string"}}
        },"required":["title"],"additionalProperties":False}}

_configure_reference_fill_v4()

# v5: expose image_text and image source parameters to Agent.
_ppt_slide_props = next(t["function"] for t in TOOLS
    if t.get("function",{}).get("name")=="generate_ppt")["parameters"]["properties"]["slides"]["items"]["properties"]
_ppt_slide_props["layout"]["enum"] = list(dict.fromkeys(_ppt_slide_props["layout"]["enum"] + ["image_text"]))
_ppt_slide_props["image"] = {
    "type":"object",
    "properties":{
        "source":{"type":"string","enum":["auto","local","web","ai"]},
        "path":{"type":"string"},
        "query":{"type":"string"},
        "prompt":{"type":"string"},
        "factual":{"type":"boolean"}
    },
    "additionalProperties":False
}

# Phase 3 repository intelligence tools
INDEX_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "search_symbols",
            "description": "用符号级 BM25 检索函数、类和模块。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "path": {"type": "string"},
                    "kind": {
                        "type": "string",
                        "enum": ["function", "class", "method", "module",
                                 "async_function", "async_method"],
                    },
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_symbol",
            "description": "按 symbol_id 或限定名读取函数/类源码，支持行范围。",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol_id": {"type": "string"},
                    "qualified_name": {"type": "string"},
                    "path": {"type": "string"},
                    "start_line": {"type": "integer"},
                    "end_line": {"type": "integer"},
                    "max_chars": {"type": "integer"},
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_references",
            "description": "查询反向依赖/调用者，带路径与置信度。",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol_id": {"type": "string"},
                    "qualified_name": {"type": "string"},
                    "path": {"type": "string"},
                    "depth": {"type": "integer", "minimum": 1, "maximum": 2},
                    "max_nodes": {"type": "integer", "minimum": 1, "maximum": 200},
                    "relations": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_dependencies",
            "description": "查询正向依赖，带路径与置信度。",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol_id": {"type": "string"},
                    "qualified_name": {"type": "string"},
                    "path": {"type": "string"},
                    "depth": {"type": "integer", "minimum": 1, "maximum": 2},
                    "max_nodes": {"type": "integer", "minimum": 1, "maximum": 200},
                    "relations": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "locate_bug",
            "description": (
                "基于 Bug 描述、测试日志和堆栈执行混合检索，返回可解释的"
                "候选代码和预算内证据。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "description": {"type": "string"},
                    "traceback": {"type": "string"},
                    "target_tests": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "max_chars": {"type": "integer"},
                    "top_k": {"type": "integer"},
                },
                "required": ["description"],
                "additionalProperties": False,
            },
        },
    },
]
TOOLS.extend(INDEX_TOOLS)
validate_tools(TOOLS)
