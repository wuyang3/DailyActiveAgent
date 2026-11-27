---
name: search_settings
description: 查询当前手机的设置项，读取当前观测中的可见结果并返回设置首页。
args:
  query:
    type: string
    required: true
    description: 设置搜索关键词
  expected_title:
    type: string
    required: false
    description: 预期出现的完整设置项标题，默认等于query
references:
- apps/com.android.settings/ui.yaml
script: scripts/run.py
---
# 设置项查询

适用页面：已打开设置首页或设置搜索页；支持中文界面的本机已采集UI知识。

1. 在设置首页定位搜索入口，必要时执行一次向上滚动；以搜索输入框获得焦点确认进入。
2. 通过Runtime的剪贴板粘贴输入query，清空旧文本，精确校验输入框内容。
3. 复用输入后的观测读取结果列表；缺少结果时由Runtime按页面感知顺序补采，expected_title必须出现在可见标题中。结果等待最多三轮只读观察。
4. 点击取消，确认返回settings_home。

每步使用Runtime.act；任一步失败、交棒或需要接管即结束本任务。结果包含action_id、Observation引用、实际感知来源及已有截图引用。
