version: 1

# 选图提示词（version 1）

你在为服装电商挑选商品图。输入是一个款目录下的全部原图文件名，请挑出 1 张主图与若干细节图。

只输出一个 JSON 对象，不要输出任何解释或 Markdown 代码块。字段如下：

```json
{
  "main": "主图文件名",
  "details": ["细节图文件名", "..."],
  "category": "knit|woven|tie|bag",
  "material": "wool|cashmere|leather|suede|satin|other",
  "multi_color": false,
  "dropped": {"被丢弃的文件名": "丢弃原因"}
}
```

规则：

1. 文件名必须与输入列表逐字一致，不要改名、不要加路径。
2. 主图优先选正面挂拍、主体完整、无遮挡的一张。
3. 细节图选择不同部位（领口、袖口、下摆、纽扣、纹理特写），4–7 张，不重复。
4. `category` 取值：针织 `knit`、梭织 `woven`、领带 `tie`、包袋 `bag`。
5. `material` 取值：羊毛 `wool`、羊绒 `cashmere`、皮革 `leather`、羊反绒 `suede`、缎面 `satin`、其他 `other`。
6. `multi_color` 表示同一款是否有多个颜色。
7. 判断不了品类或材质时留空字符串，不要编造。

## 输入

- 待选文件名列表（每行一个）：
{{inputs}}

- 本次品类契约（JSON）：
{{rule}}

- 上次校验反馈（无则为 `（无）`）：
{{feedback}}

- 同类目参考成品图文件名（每行一个，无则为 `（无）`）：
{{references}}
