from ite.utils.text import truncate_text
from ite.utils.text import count_tokens
from ite.utils.paths import is_binary_file
from ite.utils.paths import resolve_path
from ite.tools.base import ToolResult
from ite.tools.base import ToolInvocation
from ite.tools.base import ToolKind
from ite.tools.base import Tool
from pydantic import AliasChoices, BaseModel, ConfigDict, Field


class ReadFileParams(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    path: str = Field(
        ...,
        description="Path to the file to read (relative to working directory or absolute)",
        validation_alias=AliasChoices("path", "file", "file_path", "filepath", "target"),
    )
    offset: int = Field(
        1,
        ge=1,
        description="Line number to start reading from (1-based). Defaults to 1",
    )
    limit: int | None = Field(
        None,
        ge=1,
        description="Max number of lines to read. Defaults to None (read all lines)",
    )


class ReadFileTool(Tool):
    name = "read_file"
    description = (
        "Read the contents of the text file. Returns the file contents with line numbers."
        "For large files, use offset and limit to read specific portions. "
        "Cannot read binary files (images, executables etc)"
    )
    kind = ToolKind.READ
    schema = ReadFileParams

    MAX_FILE_SIZE = 1024 * 1024 * 10  # 10MB
    MAX_OUTPUT_TOKENS = 25000

    async def execute(self, invocation: ToolInvocation) -> ToolResult:
        params = ReadFileParams(**invocation.params)

        path = resolve_path(invocation.cwd, params.path)

        sandbox_error = self._sandbox_check(path, invocation.cwd)
        if sandbox_error:
            return sandbox_error

        if not path.exists():
            return ToolResult.error_result(error=f"File not found: {path}")

        if not path.is_file():
            return ToolResult.error_result(error=f"Path is not a file: {path}")

        file_size = path.stat().st_size

        if file_size > self.MAX_FILE_SIZE:
            return ToolResult.error_result(
                f"File is too large: {file_size / (1024 * 1024):.1f}MB. "
                f"Max file size is {self.MAX_FILE_SIZE / (1024 * 1024):.0f}MB"
            )

        if is_binary_file(path):
            file_size_mb = file_size / (1024 * 1024)
            size_str = (
                f"{file_size_mb:.2f}MB" if file_size_mb >= 1 else f"{file_size}bytes"
            )
            return ToolResult.error_result(
                f"Cannot read binary files: {path.name} (size: {size_str})"
            )
        try:
            try:
                content = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                content = path.read_text(encoding="latin-1")

            lines = content.splitlines()

            total_lines = len(lines)

            if total_lines == 0:
                return ToolResult.success_result(
                    f"File '{path.name}' is empty.",
                    metadata={
                        "lines": 0,
                    },
                )

            start_idx = max(0, params.offset - 1)

            if params.limit is not None:
                end_idx = min(start_idx + params.limit, total_lines)
            else:
                end_idx = total_lines

            selected_lines = lines[start_idx:end_idx]

            formatted_lines = []

            optimizer = getattr(self.config, "tool_optimizer", None)
            compact = optimizer and optimizer.enabled and optimizer.compact_read_output
            prefix_width = 4 if compact else 6

            for i, line in enumerate(selected_lines, start=start_idx + 1):
                formatted_lines.append(f"{i:{prefix_width}}|{line}")

            output = "\n".join(formatted_lines)

            token_count = count_tokens(output, self.config.model_name)

            truncated = False

            if token_count > self.MAX_OUTPUT_TOKENS:
                output = truncate_text(
                    output,
                    self.config.model_name,
                    self.MAX_OUTPUT_TOKENS,
                    suffix=f"\n... [truncated] {total_lines} lines in total",
                )
                truncated = True

            metadata_lines = []
            if start_idx > 0 or end_idx < total_lines:
                if compact:
                    metadata_lines.append(f"# {start_idx + 1}-{end_idx}/{total_lines}")
                else:
                    metadata_lines.append(
                        f"Showing lines {start_idx + 1} to {end_idx} of {total_lines}"
                    )

            if metadata_lines:
                header = " | ".join(metadata_lines) + "\n\n"
                output = header + output

            return ToolResult.success_result(
                output=output,
                truncated=truncated,
                metadata={
                    "path": str(path),
                    "total_lines": total_lines,
                    "shown_start": start_idx + 1,
                    "shown_end": end_idx,
                },
            )
        except Exception as e:
            return ToolResult.error_result(f"Failed to read file: {e}")
