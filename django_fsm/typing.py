# Copyright (c) 2017-2020, Mikhail Podgurskiy
# All Rights Reserved.

# This work is licensed under AGPL defined in file 'LICENSE' with the
# additional permissions of 'LICENSE_EXCEPTION', both part of this package.

from typing import TYPE_CHECKING, Any, Awaitable, Callable, List, Mapping, TypeVar, Union
from .this_object import ThisObject

if TYPE_CHECKING:
    from .base import State, TransitionMethod, Transition  # NOQA

#: The flow class a predicate is registered on. Left free so a typed
#: predicate (e.g. ``Callable[[Publication], bool]``) flows through to
#: ``state.transition(conditions=...)`` without losing its parameter type.
T = TypeVar("T")

UserModel = Any
StateValue = Any
ConditionResult = Union[bool, "State.CONDITION"]
Condition = Union[
    ThisObject, Callable[[T], Union[ConditionResult, Awaitable[ConditionResult]]]
]
Permission = Union[ThisObject, Callable[[T, Any], Union[bool, Awaitable[bool]]]]
StateTransitions = Mapping["TransitionMethod", List["Transition"]]
TransitionFunction = Callable[..., Any]
