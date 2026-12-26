# OBJ8 Animation Bridge

把 X-Plane OBJ8 中由 dataref 驱动的动画绑定到已导入的 Blender 网格。已在 Blender 5.3.1 验证。脚本只读 OBJ8 和输入工程，输出使用新路径，便于与原工程对照。

## 只解析动画

普通 Python 3 即可运行。为每个 OBJ8 输出命令、原始行号、输入键、循环周期、绘制范围和未执行的其他渲染指令。

~~~powershell
python obj8_animation_bridge.py "D:/Assets/Aircraft/objects" --inventory "D:/Assets/obj8-animations.json"
~~~

## 绑定到 Blender

使用 Blender 自带的 Python。输入工程中，每份 OBJ8 的目标网格可以放在以 OBJ8 文件名命名的集合中。脚本仅在三角面数量得到唯一候选时自动绑定，并用实际网格形状复核。重名、形状重复、合并网格或不同拓扑的零件应提供绑定表。

~~~powershell
blender --background --factory-startup --disable-autoexec --python-exit-code 1 --python obj8_animation_bridge.py -- "D:/Assets/Aircraft/objects" --blend "D:/Assets/Aircraft-Mesh.blend" --profile "D:/Assets/obj8-profile.json" --output "D:/Assets/Aircraft-Animated.blend" --inventory "D:/Assets/obj8-binding.json"
~~~

绑定表按 OBJ8 文件相对路径或不带扩展名的文件名索引。绘制区段使用该组第一条 TRIS 的行号。mesh 指向一个独立 Blender 网格；faces_of 用于定位被合在同一网格内的静态指示片。domains 和 defaults 可覆盖预览控制量的范围和初值。

~~~json
{
  "defaults": {"example/visibility": 1.0},
  "domains": {"example/spin_deg": [0.0, 360.0]},
  "objects": {
    "panel.obj": {
      "240": {"mesh": "SwitchHandle"},
      "251": {"faces_of": "Panel"}
    }
  }
}
~~~

匹配使用几何配准，长力臂零件或导出姿态不同的部件仍保留自己的轴心。典型机体对应 OBJ8 到 Blender 的坐标转换为 (x, -z, y)，单位米。脚本未读取 ACF 挂载偏移或飞机坐标偏置。存在独立挂载偏移的资产需先确认同一装配坐标系。

## 使用动画工程

- 在 Outliner 中展开 OBJ8 Animation，选择 OBJ8 | DataRefs。在物体属性的自定义属性中调整数据输入；完整路径见属性说明，也可查 JSON 和 Blender 文本 OBJ8 Animation | Binding。
- 在 Dope Sheet 的 Action Editor 给控制器挑选 OBJ8 Preview 开头的动作。第 1–121 帧从该输入的预览低值扫到高值。动作默认未分配，可独立预览各输入，也可直接用一组自定义属性同时操纵多个系统。
- 准备导出时，在目标 rig 上烘焙计算后的变换。OBJ8 dataref 驱动和 Blender 预览动作本身不替代 Unity 或 VRChat 的输入绑定。
- CMND= 作为预览数值处理。灯光、发光材质、操控区和 X-Plane 命令只记录，不运行；没有 TRIS 的变换节点会保留为空对象。
