"""把按钮渲染时展示的值绑定到点击：回调只保存，下一次重绘消费一次。

Streamlit 的回调参数登记于上一次渲染，因此点击后的重绘必须先取走绑定值，
再按本页业务规则核对差异；条件不一致时丢弃本次动作，下一次刷新不能补交。
"""

import streamlit as st

_PREFIX = "factor_bound_click_"


def bind_click(key: str, displayed: object) -> None:
    """作为 on_click 保存按钮渲染时传入的独立值；回调本身不计算。"""
    st.session_state[f"{_PREFIX}{key}"] = displayed


def take_click(key: str) -> object | None:
    """弹出一次该按钮绑定的值；本次没有点击时返回 None。"""
    return st.session_state.pop(f"{_PREFIX}{key}", None)
