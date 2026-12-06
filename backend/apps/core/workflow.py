"""声明式状态流转：模型在 STATUS_FLOW 里列出每个状态允许变到哪些状态，保存时统一核对。

服务层各动作仍先用 state() 校验「这个动作在当前状态能不能做」；这里是最后一道全局约束：
不论哪段代码改了 status，只要变化不在流转表里，保存就会被拒绝（409），不会把单据推进到非法状态。
新建记录不受限制（初始状态由各创建动作决定）；queryset.update() 不经过 save，不在本约束范围内。
"""

import os
from collections.abc import Mapping

from .api import Conflict

# 只记录不拦截：用于从完整测试集中收集实际发生的流转，核对流转表是否遗漏（仅测试/排查时设置）。
RECORD_PATH = os.environ.get('STATUS_FLOW_RECORD', '')


class StatusFlowError(Conflict):
    default_detail = '当前状态不允许此操作，请刷新后确认。'
    default_code = 'illegal_status_transition'


class StatusFlow:
    """混入到带 status 字段的业务模型；子类定义 STATUS_FLOW = {原状态: {允许的新状态, ...}}。"""

    STATUS_FLOW: Mapping[str, frozenset[str] | set[str]] = {}

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        # 延迟加载（only/defer）未取 status 时记为未知，不做核对。
        instance._status_loaded = instance.__dict__.get('status')
        return instance

    def save(self, *args, **kwargs):
        before = getattr(self, '_status_loaded', None)
        after = self.__dict__.get('status')
        if before is not None and after is not None and before != after and not self._state.adding:
            allowed = self.STATUS_FLOW.get(before, ())
            if after not in allowed:
                if RECORD_PATH:
                    import traceback

                    frames = [f for f in traceback.extract_stack()[:-1] if '/apps/' in f.filename]
                    where = next((f'{f.filename.split("/apps/")[1]}:{f.lineno}' for f in reversed(frames)), '?')
                    origin = next((f'{f.filename.split("/apps/")[1]}:{f.lineno}' for f in frames), '?')
                    with open(RECORD_PATH, 'a', encoding='utf-8') as handle:
                        handle.write(f'{type(self).__name__}\t{before}\t{after}\t{where}\t{origin}\n')
                else:
                    raise StatusFlowError(self.status_flow_message(before, after))
        result = super().save(*args, **kwargs)
        self._status_loaded = self.__dict__.get('status')
        return result

    def refresh_from_db(self, *args, **kwargs):
        super().refresh_from_db(*args, **kwargs)
        if 'status' in self.__dict__:
            self._status_loaded = self.__dict__['status']

    def status_flow_message(self, before, after):
        field = self._meta.get_field('status')
        labels = dict(field.choices or ())
        return (
            f'{getattr(self, "STATUS_FLOW_LABEL", "单据")}不能从「{labels.get(before, before)}」'
            f'变为「{labels.get(after, after)}」，请刷新后确认当前状态。'
        )


def flow_edges(model):
    """流转表展开为 (原状态, 新状态) 集合，供文档与测试使用。"""
    return {(src, dst) for src, targets in model.STATUS_FLOW.items() for dst in targets}


def render_flows(models):
    """把各模型的流转表渲染成 docs/STATUS_FLOWS.md；测试核对文档与代码一致。"""
    out = [
        '# 单据状态流转',
        '',
        '本文由 `apps.core.workflow.render_flows` 根据各模型的 `STATUS_FLOW` 生成，测试会核对与代码一致；',
        '修改流转表后以 `UPDATE_FLOW_DOC=1` 运行 `apps.business.tests.test_models.StatusFlowTests` 重新生成本文。',
        '',
        '服务层各动作先校验「当前状态能否执行该动作」；模型保存时再核对状态变化是否在下表中，表外变化一律拒绝（409）。',
        '新建记录的初始状态由创建动作决定，不受本表限制。',
        '',
    ]
    for model in sorted(models, key=lambda m: m.__name__):
        labels = dict(model._meta.get_field('status').choices)
        out += [f'## {model.STATUS_FLOW_LABEL}（`{model.__name__}`）', '', '| 当前状态 | 可变为 |', '|---|---|']
        for src, targets in model.STATUS_FLOW.items():
            allowed = '、'.join(labels[t] for t in sorted(targets, key=list(labels).index)) or '—（终态）'
            out.append(f'| {labels[src]} | {allowed} |')
        out.append('')
    return '\n'.join(out)


def flow_models():
    from django.apps import apps

    return [m for m in apps.get_models() if issubclass(m, StatusFlow)]


def flow_doc_path():
    from django.conf import settings

    return settings.BASE_DIR.parent / 'docs' / 'STATUS_FLOWS.md'
