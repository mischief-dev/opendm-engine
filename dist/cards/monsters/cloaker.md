---
id: monsters:cloaker
type: monsters
name: "Cloaker"
summary: "CR 8 Large aberration (chaotic neutral); AC 14, HP 91, XP 3900"
license: CC-BY-4.0
source: "System Reference Document 5.2 (SRD 5.2) by Wizards of the Coast LLC, https://www.dndbeyond.com/srd"
refs:
  - ability-scores:str
  - ability-scores:wis
  - conditions:frightened
  - damage-types:piercing
  - damage-types:slashing
  - proficiencies:skill-stealth
  - spells:mirror-image
---
# Cloaker (`monsters:cloaker`)
*Large aberration, chaotic neutral* | **CR** 8 (XP 3,900; PB +3)
**AC** 14 | **HP** 91 (14d10 + 14) | **Speed** 10 ft., fly 40 ft.
**STR** 17 (+3) | **DEX** 15 (+2) | **CON** 12 (+1) | **INT** 13 (+1) | **WIS** 14 (+2) | **CHA** 7 (-2)
**Skills:** [Skill: Stealth](../proficiencies/skill-stealth.md) +5
**Condition Immunities:** [Frightened](../conditions/frightened.md)
**Senses:** Darkvision 120 ft., Passive Perception 12
**Languages:** Deep Speech, Undercommon

## Traits
- **Light Sensitivity.** While in Bright Light, the cloaker has Disadvantage on attack rolls.

## Actions
- **Multiattack.** The cloaker makes one Attach attack and two Tail attacks.
- **Attach.** Melee Attack Roll: +6, reach 5 ft. Hit: 13 (3d6 + 3) Piercing damage. If the target is a Large or smaller creature, the cloaker attaches to it. While the cloaker is attached, the target has the Blinded condition, and the cloaker can’t make Attach attacks against other targets. In addition, the cloaker halves the damage it takes (round down), and the target takes the same amount of damage. The cloaker can detach itself by spending 5 feet of movement. The target or a creature within 5 feet of it can take an action to try to detach the cloaker, doing so by succeeding on a DC 14 Strength (Athletics) check.
- **Tail.** Melee Attack Roll: +6, reach 10 ft. Hit: 8 (1d10 + 3) Slashing damage.

## Bonus Actions
- **Moan.** Wisdom Saving Throw: DC 13, each creature in a 60-foot Emanation originating from the cloaker. Failure: The target has the Frightened condition until the end of the cloaker’s next turn. Success: The target is immune to this cloaker’s Moan for the next 24 hours.
- **Phantasms (1/short or long rest).** The cloaker casts the Mirror Image spell, requiring no spell components and using Wisdom as the spellcasting ability. The spell ends early if the cloaker starts or ends its turn in Bright Light.
  - Other: [Mirror Image](../spells/mirror-image.md) (level 2)

---
This work includes material from the System Reference Document 5.2 (“SRD 5.2”) by Wizards of the Coast LLC, available at https://www.dndbeyond.com/srd. The SRD 5.2 is licensed under the Creative Commons Attribution 4.0 International License, available at https://creativecommons.org/licenses/by/4.0/legalcode. Reformatted and cross-linked by Mischief Dev LLC.
