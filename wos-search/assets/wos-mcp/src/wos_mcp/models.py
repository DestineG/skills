from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class QueryRow(StrictModel):
    """A native fielded-search row; boolean connects this row to the previous row."""

    field: str = Field(min_length=1, max_length=40, pattern=r"^[A-Za-z][A-Za-z0-9_]*$")
    text: str = Field(min_length=1, max_length=20000)
    boolean: Literal["AND", "OR", "NOT"] = "AND"


class FacetRequest(StrictModel):
    index: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_ -]+$")
    kind: Literal["Value", "Field_D"] = "Value"
    limit: int = Field(default=10, ge=1, le=500)

    def native(self) -> str:
        return f"{self.index}.{self.kind}.{self.limit}"


class RefineFilter(StrictModel):
    """Use index/value tokens returned by WoS facets; not translated display labels."""

    index: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_ -]+$")
    values: list[str] = Field(min_length=1, max_length=500)
    exclude: bool = False


class SearchRequest(StrictModel):
    query: str | None = Field(default=None, min_length=1, max_length=40000)
    rows: list[QueryRow] | None = Field(default=None, min_length=1, max_length=50)
    database: str = Field(default="WOSCC", pattern=r"^[A-Z][A-Z0-9_-]{1,39}$")
    editions: list[str] | None = None
    year_start: int | None = Field(default=None, ge=1000, le=9999)
    year_end: int | None = Field(default=None, ge=1000, le=9999)
    exact_search: bool = False
    sort: str = Field(
        default="relevance", min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_ -]+$"
    )
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=50)
    facets: list[FacetRequest] = Field(
        default_factory=lambda: [
            FacetRequest(index="PY", kind="Field_D"),
            FacetRequest(index="DT"),
            FacetRequest(index="OA"),
        ],
        max_length=50,
    )
    save_history: bool = False

    @model_validator(mode="after")
    def validate_query(self) -> "SearchRequest":
        if (self.query is None) == (self.rows is None):
            raise ValueError("Supply exactly one of query (native advanced syntax) or rows.")
        if (self.year_start is None) != (self.year_end is None):
            raise ValueError("Supply both year_start and year_end, or neither.")
        if self.year_start is not None and self.year_start > self.year_end:
            raise ValueError("year_start must not exceed year_end.")
        if self.editions and self.database != "WOSCC":
            raise ValueError("editions are supported only for WOSCC.")
        if self.rows and self.rows[0].boolean != "AND":
            raise ValueError("The first row has no preceding row; leave its boolean as AND.")
        return self

    def native_rows(self) -> list[dict]:
        if self.query is not None:
            query = self.query
            if self.year_start is not None:
                query = f"({query}) AND PY=({self.year_start}-{self.year_end})"
            return [{"rowText": query}]
        result = []
        for i, row in enumerate(self.rows or []):
            item = {"rowField": row.field, "rowText": row.text}
            if i:
                item["rowBoolean"] = row.boolean
            result.append(item)
        if self.year_start is not None:
            parts = []
            for i, row in enumerate(self.rows or []):
                parts.append(f"{' ' + row.boolean + ' ' if i else ''}{row.field}=({row.text})")
            return [{"rowText": f"({''.join(parts)}) AND PY=({self.year_start}-{self.year_end})"}]
        return result

    def body(self) -> dict:
        search = {
            "mode": "general",
            "database": self.database,
            "query": self.native_rows(),
            "sets": [],
            "options": {"lemmatize": "Off" if self.exact_search else "On"},
        }
        if self.editions:
            search["editions"] = self.editions
        return {
            "product": self.database,
            "searchMode": "general",
            "viewType": "search",
            "serviceMode": "summary",
            "search": search,
            "retrieve": {
                "first": (self.page - 1) * self.page_size + 1,
                "count": self.page_size,
                "history": self.save_history,
                "jcr": False,
                "sort": self.sort,
                "analyzes": [f.native() for f in self.facets],
                "locale": "en",
            },
            "eventMode": None,
        }
