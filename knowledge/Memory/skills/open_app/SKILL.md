---
name: open_app
description: 通过已验证的桌面结构路线打开App，按session设备知识复用入口。
args:
  app_id:
    type: string
    required: true
references:
- apps/com.android.launcher/ui.yaml
- apps/com.wudaokou.hippo/ui.yaml
script: scripts/run.py
---
# 打开已记录桌面入口的App

当前已采集本机launcher与盒马UI。运行前，设备desktop_entries须包含对应App经验证的结构路线。

1. 读取当前手机现场；目标包已在前台时返回观察证据。
2. 经Runtime的android_home返回桌面，核对前台包名。
3. 核对保存的页面锚点。必要时左右各最多六次翻页寻找，并逐步比较页面元素特征。
4. 按结构定位器点击文件夹名称、App图标，以目标包名确认打开。
5. 返回action_id、Observation和截图引用；动作失败立即返回，后续由Agent处理。

入口缺失或定位器失效时返回具体错误，交由Agent重新探索并验证路线。
