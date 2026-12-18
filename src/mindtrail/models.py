"""Core Pydantic data models and enums for MindTrail."""

from __future__ import annotations

from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field


class TaskStatus(str, Enum):
    active = "active"
    done = "done"
    archived = "archived"


class NodeType(str, Enum):
    goal = "goal"
    explore = "explore"
    hypothesis = "hypothesis"
    decision = "decision"
    impl = "impl"
    pitfall = "pitfall"
    conclusion = "conclusion"


class NodeStatus(str, Enum):
    todo = "todo"
    active = "active"
    done = "done"
    dead_end = "dead_end"
    blocked = "blocked"


class EdgeRelation(str, Enum):
    depends_on = "depends_on"
    refutes = "refutes"
    supersedes = "supersedes"
    relates_to = "relates_to"


class ArtifactKind(str, Enum):
    file = "file"
    commit = "commit"
    doc = "doc"
    url = "url"
    snippet = "snippet"


class SessionStatus(str, Enum):
    active = "active"
    paused = "paused"
    closed = "closed"


class Task(BaseModel):
    id: str
    title: str
    goal: str = ""
    workspace: str = ""
    status: TaskStatus = TaskStatus.active
    tags: list[str] = Field(default_factory=list)
    created_at: str
    updated_at: str


class Node(BaseModel):
    id: str
    task_id: str
    parent_id: Optional[str] = None
    type: NodeType = NodeType.explore
    status: NodeStatus = NodeStatus.todo
    title: str
    summary: str = ""
    session_id: Optional[str] = None
    tags: list[str] = Field(default_factory=list)
    created_at: str
    updated_at: str


class Edge(BaseModel):
    id: str
    task_id: str
    from_node: str
    to_node: str
    relation: EdgeRelation = EdgeRelation.relates_to
    note: str = ""
    created_at: str


class Artifact(BaseModel):
    id: str
    task_id: str
    node_id: str
    kind: ArtifactKind = ArtifactKind.file
    uri: str
    description: str = ""
    content_preview: str = ""
    created_at: str


class Session(BaseModel):
    id: str
    task_id: str
    focus_node_id: Optional[str] = None
    parent_session_id: Optional[str] = None
    agent_name: str = ""
    title: str = ""
    external_id: str = ""
    status: SessionStatus = SessionStatus.active
    handoff_note: str = ""
    created_at: str
    updated_at: str


class Event(BaseModel):
    ts: str
    event: str
    task_id: str
    session_id: Optional[str] = None
    payload: dict[str, Any] = Field(default_factory=dict)


class TaskSnapshot(BaseModel):
    task: Task
    nodes: list[Node] = Field(default_factory=list)
    edges: list[Edge] = Field(default_factory=list)
    artifacts: list[Artifact] = Field(default_factory=list)
    sessions: list[Session] = Field(default_factory=list)
    events: list[Event] = Field(default_factory=list)
