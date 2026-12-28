import argparse
import json
import os
import subprocess
import requests
import pandas as pd


# Data sources (no fallback)
main_js_url = 'https://w01y.kancolle-server.com/kcs2/js/main.js'
main_js_path = './main.js'
api_start2_json_url = 'https://raw.githubusercontent.com/Tibowl/api_start2/master/start2.json'
api_start2_json_path = './api_start2.json'

REQUEST_HEADERS = {
    'User-Agent': (
        'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
        'AppleWebKit/537.36 (KHTML, like Gecko) '
        'Chrome/126.0.0.0 Safari/537.36'
    )
}

# Canonical consumable ordering for deterministic output (any newly added IDs follow in numeric order)
CONSUMABLE_ORDER = [58, 65, 78, 3, 2, 77, 75, 94, 100, 4, 104]
CONSUMABLE_ORDER_INDEX = {item_id: idx for idx, item_id in enumerate(CONSUMABLE_ORDER)}

# Embedded Node.js extractor (kept inline because *.js is gitignored).
# Dynamically deobfuscates main.js strings and evaluates ShipUpgradeModel,
# ShipUpgradeModelHolder, KaizoValidateModel's key->id map, and convertSlotItem.
JS_EXTRACTOR = r"""
const fs = require('fs');
const vm = require('vm');

const [, mainJsPath, start2Path] = process.argv;
const mainCode = fs.readFileSync(mainJsPath, 'utf8');
const start2 = JSON.parse(fs.readFileSync(start2Path, 'utf8'));

function extractBalanced(src, openIdx, openCh, closeCh) {
  let depth = 0;
  let inStr = null;
  let esc = false;
  for (let i = openIdx; i < src.length; i++) {
    const ch = src[i];
    if (inStr) {
      if (esc) {
        esc = false;
        continue;
      }
      if (ch === '\\') {
        esc = true;
        continue;
      }
      if (ch === inStr) inStr = null;
      continue;
    }
    if (ch === '"' || ch === "'" || ch === '`') {
      inStr = ch;
      continue;
    }
    if (ch === openCh) {
      depth++;
    } else if (ch === closeCh) {
      depth--;
      if (depth === 0) return src.slice(openIdx, i + 1);
    }
  }
  throw new Error(`Unbalanced ${openCh}${closeCh} starting at index ${openIdx}`);
}

function extractFunctionDecl(src, fnName) {
  const re = new RegExp(`\\bfunction\\s+${fnName}\\s*\\(`);
  const m = src.match(re);
  if (!m) {
    throw new Error(`Failed to locate function ${fnName} in main.js`);
  }
  const parenOpen = m.index + m[0].length - 1;
  const params = extractBalanced(src, parenOpen, '(', ')');
  const braceStart = src.indexOf('{', parenOpen + params.length);
  const body = extractBalanced(src, braceStart, '{', '}');
  const end = braceStart + body.length;
  return { start: m.index, end, text: src.slice(m.index, end) };
}

// 1. Deobfuscate string table agnostically (independent of variable names, hex offsets, and wrapper order)
const rotRe = /\(function\s*\(\s*(_0x[0-9a-f]+)\s*,\s*(_0x[0-9a-f]+)\s*\)\s*\{/g;
let rotMatch = null;
let fnStart = -1;
let callOpen = -1;
let callArgs = '';
let arrName = '';
let decName = '';

while ((rotMatch = rotRe.exec(mainCode)) !== null) {
  const candidateFnStart = rotMatch.index + 1;
  const braceStart = rotMatch.index + rotMatch[0].length - 1;
  let candidateBody;
  try {
    candidateBody = extractBalanced(mainCode, braceStart, '{', '}');
  } catch (_) {
    continue;
  }
  if (!candidateBody.includes('parseInt(') || !candidateBody.includes('while(')) {
    continue;
  }
  const candidateCallOpen = mainCode.indexOf('(', braceStart + candidateBody.length);
  if (candidateCallOpen < 0) continue;
  let candidateCallArgs;
  try {
    candidateCallArgs = extractBalanced(mainCode, candidateCallOpen, '(', ')');
  } catch (_) {
    continue;
  }
  const arrMatch = candidateCallArgs.match(/^\(\s*(_0x[0-9a-f]+)\s*,/);
  if (!arrMatch) continue;
  const parseCallMatch = candidateBody.match(/parseInt\s*\(\s*(_0x[0-9a-f]+)\s*\(/);
  if (!parseCallMatch) continue;

  const calledFn = parseCallMatch[1];
  const aliasMatch = candidateBody.match(new RegExp(`\\b${calledFn}\\s*=\\s*(_0x[0-9a-f]+)\\b`));
  fnStart = candidateFnStart;
  callOpen = candidateCallOpen;
  callArgs = candidateCallArgs;
  arrName = arrMatch[1];
  decName = aliasMatch ? aliasMatch[1] : calledFn;
  break;
}

if (!rotMatch) {
  throw new Error('Failed to locate string-array rotator IIFE in main.js');
}

const rotatorText = '(' + mainCode.slice(fnStart, callOpen + callArgs.length) + ');';
const decDecl = extractFunctionDecl(mainCode, decName);
const arrDecl = extractFunctionDecl(mainCode, arrName);

const decSandbox = {};
vm.runInNewContext(`${decDecl.text}\n${arrDecl.text}\n${rotatorText}\nthis.decode = ${decName};`, decSandbox);

const spans = [
  { start: rotMatch.index, end: callOpen + callArgs.length },
  { start: decDecl.start, end: decDecl.end },
  { start: arrDecl.start, end: arrDecl.end },
].sort((a, b) => b.start - a.start);
let body = mainCode;
for (const sp of spans) {
  body = body.slice(0, sp.start) + body.slice(sp.end);
}

const aliasSet = new Set([decName]);
let changed = true;
while (changed) {
  changed = false;
  for (const m of body.matchAll(/\b(_0x[0-9a-f]+)\s*=\s*(_0x[0-9a-f]+)\b/g)) {
    if (aliasSet.has(m[2]) && !aliasSet.has(m[1])) {
      aliasSet.add(m[1]);
      changed = true;
    }
  }
}

const decoded = body.replace(/\b(_0x[0-9a-f]+)\((0x[0-9a-f]+)\)/g, (full, fn, hex) => {
  if (!aliasSet.has(fn)) return full;
  try {
    const val = decSandbox.decode(parseInt(hex, 16));
    if (typeof val === 'string') return JSON.stringify(val);
  } catch (e) {}
  return full;
});

// 2. Extract ShipUpgradeModel class body
const mUpModel = decoded.match(/\["ShipUpgradeModel"\]=class\s*\{/);
if (!mUpModel) {
  throw new Error('Failed to locate ShipUpgradeModel class in main.js');
}
const upModelClassBody = extractBalanced(decoded, mUpModel.index + mUpModel[0].length - 1, '{', '}');
const objUtilVarMatch = upModelClassBody.match(/([a-zA-Z0-9_$]+)\["ObjUtil"\]\["getNumber"\]/);
const objUtilVar = objUtilVarMatch ? objUtilVarMatch[1] : '_objUtil';

// 3. Extract ShipUpgradeModelHolder class body
const mHolderExport = decoded.match(/\["ShipUpgradeModelHolder"\]=void\s+(?:0x0|0)\b/);
if (!mHolderExport) {
  throw new Error('Failed to locate ShipUpgradeModelHolder export in main.js');
}
const idxHolderExport = mHolderExport.index;
const mHolderClass = decoded.slice(idxHolderExport).match(/class\s+([a-zA-Z0-9_$]+)\s*\{/);
if (!mHolderClass) {
  throw new Error('Failed to locate ShipUpgradeModelHolder class in main.js');
}
const holderClassBody = extractBalanced(
  decoded,
  idxHolderExport + mHolderClass.index + mHolderClass[0].length - 1,
  '{',
  '}'
);

// 4. Extract KaizoValidateModel key -> item ID mapping
const idxKaizoVal = decoded.indexOf('["KaizoValidateModel"]');
if (idxKaizoVal < 0) {
  throw new Error('Failed to locate KaizoValidateModel in main.js');
}
const kaizoChunk = decoded.slice(Math.max(0, idxKaizoVal - 2000), idxKaizoVal + 3000);
const mKeyMap = kaizoChunk.match(/\{[^{}]*['"]ammo['"]\s*:\s*(?:0x20|32)\b/);
if (!mKeyMap) {
  throw new Error('Failed to locate KaizoValidateModel key->id map in main.js');
}
const keyMapSrc = extractBalanced(kaizoChunk, mKeyMap.index, '{', '}');
const keyToId = vm.runInNewContext(`(${keyMapSrc})`);

// 5. Extract convertSlotItem dummy ID -> { mst_id, level } mapping
const idxConvert = decoded.indexOf('["getDummy2SlotIdKeys"]=');
if (idxConvert < 0) {
  throw new Error('Failed to locate getDummy2SlotIdKeys in main.js');
}
const convChunk = decoded.slice(idxConvert, idxConvert + 3000);
const mDummyMap = convChunk.match(/new\s+Map\s*\(\s*\[\s*\[\s*(?:0x2bd|701)\b/);
if (!mDummyMap) {
  throw new Error('Failed to locate dummy->slotitem Map in main.js');
}
const dummyMapOpenParen = convChunk.indexOf('(', mDummyMap.index);
const dummyMapSrc = 'new Map' + extractBalanced(convChunk, dummyMapOpenParen, '(', ')');
const dummyToSlot = vm.runInNewContext(dummyMapSrc);

// 6. Instantiate ShipUpgradeModel and ShipUpgradeModelHolder in sandbox
const shipsById = new Map();
const rawShips = start2.api_mst_ship || [];
for (const s of rawShips) {
  if (s.api_id < 1500) {
    shipsById.set(s.api_id, {
      remodeling_level: Number(s.api_afterlv) || 0,
      remodeled_mst_id: Number(s.api_aftershipid) || 0,
      remodeling_ammo: Number(s.api_afterbull) || 0,
      remodeling_steel: Number(s.api_afterfuel) || 0,
    });
  }
}

const evalSandbox = {
  [decName]: decSandbox.decode,
  [objUtilVar]: {
    ObjUtil: {
      getNumber: (o, k) => (o && o[k] != null ? Number(o[k]) || 0 : 0),
    },
  },
};

const extAliases = new Set();
for (const m of (upModelClassBody + '\n' + holderClassBody).matchAll(/=\s*(_0x[0-9a-f]+)\b/g)) {
  extAliases.add(m[1]);
}
for (const a of extAliases) {
  if (!(a in evalSandbox)) evalSandbox[a] = () => '';
}

vm.runInNewContext(
  `
  const ShipUpgradeModel = class ${upModelClassBody};
  const ShipUpgradeModelHolder = class ${holderClassBody};
  this.ShipUpgradeModel = ShipUpgradeModel;
  this.ShipUpgradeModelHolder = ShipUpgradeModelHolder;
  `,
  evalSandbox
);

const holder = new evalSandbox.ShipUpgradeModelHolder();
holder._getMst = (id) => shipsById.get(id) || null;
holder._dic = {};
for (const item of start2.api_mst_shipupgrade || []) {
  const m = new evalSandbox.ShipUpgradeModel(item);
  // Match ShipUpgradeModelHolderEdit.setData: keep the first entry for a given mst_id_before
  if (m.mst_id_before > 0 && holder._dic[m.mst_id_before] == null) {
    holder._dic[m.mst_id_before] = m;
  }
}

const result = {};
for (const [cid, s] of shipsById.entries()) {
  if (s.remodeled_mst_id <= 0) continue;
  const req = holder.getRequires(cid);
  const consumable = [];
  const equipment = [];

  for (const [k, rawCount] of Object.entries(req)) {
    const count = Number(rawCount) || 0;
    if (count <= 0) continue;
    if (!(k in keyToId)) {
      throw new Error(`Unknown require key "${k}" (count=${count}) for ship ${cid}`);
    }
    const itemId = keyToId[k];
    if (itemId === 32 || itemId === 33) continue; // ammo, steel are top-level fields
    if (dummyToSlot.has(itemId)) {
      const slot = dummyToSlot.get(itemId);
      equipment.push(slot.level > 0 ? [slot.mst_id, count, slot.level] : [slot.mst_id, count]);
    } else {
      consumable.push([itemId, count]);
    }
  }

  result[String(cid)] = {
    api_id: s.remodeled_mst_id,
    cur_ship_id: cid,
    ammo: Number(req.ammo) || 0,
    steel: Number(req.steel) || 0,
    requires: req,
    consumable,
    equipment,
  };
}

process.stdout.write(JSON.stringify(result));
"""


def download_file(url, dest_path):
    print(f"Downloading {url}")
    resp = requests.get(url, headers=REQUEST_HEADERS, timeout=60)
    resp.raise_for_status()
    with open(dest_path, 'wb') as f:
        f.write(resp.content)
    print(f"Saved {dest_path} ({len(resp.content)} bytes)")


def main():
    parser = argparse.ArgumentParser(description='Extract KanColle remodel requirements from start2.json and main.js')
    parser.add_argument(
        '--use-cache',
        action='store_true',
        help='Reuse existing local api_start2.json and main.js instead of downloading fresh copies',
    )
    args = parser.parse_args()

    # step 0: download latest api_start2.json and main.js
    print('step 0: download latest api_start2.json and main.js')
    if args.use_cache and os.path.exists(api_start2_json_path):
        print('Using cached api_start2.json')
    else:
        download_file(api_start2_json_url, api_start2_json_path)

    if args.use_cache and os.path.exists(main_js_path):
        print('Using cached main.js')
    else:
        download_file(main_js_url, main_js_path)

    # step 1: get id2name and id2sortno from api_start2.json
    print('step 1: get id2name dict from api_start2.json')
    id2name = {}
    id2sortno = {}
    with open(api_start2_json_path, 'r', encoding='utf8') as f:
        api_start2 = json.load(f)
    for ship in api_start2['api_mst_ship']:
        id_ = ship['api_id']
        id2name[id_] = ship['api_name']
        id2sortno[id_] = ship.get('api_sortno', -1)  # 深海不存在api_sortno

    # step 1.5: 构建 poi-plugin-leveling-plan 需要的改造链数据
    print('step 1.5: build remodel chains for poi-plugin-leveling-plan')
    ships = {ship['api_id']: ship for ship in api_start2['api_mst_ship'] if ship['api_id'] < 1500}

    before_ship_map = {}
    for ship_id, ship in ships.items():
        after_id = int(ship.get('api_aftershipid', 0) or 0)
        if after_id and after_id > 0:
            before_ship_map[after_id] = ship_id

    def build_remodel_chain(ship_id):
        chain = [ship_id]
        current_id = ship_id
        while True:
            ship = ships.get(current_id)
            if not ship:
                break
            next_id = int(ship.get('api_aftershipid', 0) or 0)
            if next_id <= 0 or next_id in chain:
                break
            chain.append(next_id)
            current_id = next_id
        return chain

    remodel_chains = {ship_id: build_remodel_chain(ship_id) for ship_id in ships}
    unique_ship_ids = [sid for sid in ships if sid not in before_ship_map]

    remodel_levels = {}
    for ship_id, ship in ships.items():
        after_lv = int(ship.get('api_afterlv', 0) or 0)
        if after_lv and after_lv > 0:
            levels = [after_lv]
            next_id = int(ship.get('api_aftershipid', 0) or 0)
            while next_id > 0 and next_id in ships:
                next_ship = ships[next_id]
                next_lv = int(next_ship.get('api_afterlv', 0) or 0)
                if next_lv <= 0 or (levels and next_lv <= levels[-1]):
                    break
                levels.append(next_lv)
                next_id = int(next_ship.get('api_aftershipid', 0) or 0)
            if levels:
                last_lv = levels[-1]
                if last_lv < 100:
                    levels.extend([99, 155])
                else:
                    levels.append(155)
                remodel_levels[ship_id] = levels

    leveling_plan_data = {
        'beforeShipMap': before_ship_map,
        'remodelChains': remodel_chains,
        'uniqueShipIds': unique_ship_ids,
        'remodelLevels': remodel_levels,
    }

    with open('leveling_plan_remodel.json', 'w', encoding='utf8') as f:
        json.dump(leveling_plan_data, f, ensure_ascii=False, indent=2)

    print(f'Exported leveling_plan_remodel.json: {len(unique_ship_ids)} unique ships')

    # step 2: extract all remodel requirements by executing main.js upgrade classes in Node.js vm
    print('step 2: extract remodel requirements from main.js and api_start2.json via Node.js')
    proc = subprocess.run(
        ['node', '-e', JS_EXTRACTOR, main_js_path, api_start2_json_path],
        capture_output=True,
        text=True,
        check=True,
    )
    extracted = json.loads(proc.stdout)

    kaisou_data = {}
    kaisou_materials = {}

    for cur_ship_id_str in sorted(extracted.keys(), key=int):
        entry = extracted[cur_ship_id_str]
        cur_ship_id = int(cur_ship_id_str)
        req = entry['requires']
        consumable = sorted(
            entry['consumable'],
            key=lambda pair: (CONSUMABLE_ORDER_INDEX.get(pair[0], len(CONSUMABLE_ORDER)), pair[0]),
        )
        equipment = entry['equipment']

        kaisou_data[cur_ship_id] = {
            'name': id2name[cur_ship_id],
            'api_id': entry['api_id'],
            'cur_ship_id': cur_ship_id,
            'ammo': entry['ammo'],
            'steel': entry['steel'],
            'drawing': req.get('blueprint', 0),
            'catapult': req.get('catapult', 0),
            'report': req.get('battlereport', 0),
            'devkit': req.get('devkit', 0),
            'buildkit': req.get('buildkit', 0),
            'aviation': req.get('newkokuhesosizai', 0),
            'hokoheso': req.get('newhokohesosizai', 0),
            'arms': req.get('newhesosizai', 0),
            'boiler': req.get('boiler', 0),
            'tech': req.get('tech', 0),
            'revkit': req.get('revkit', 0),
            'arsenal': req.get('arsenalmaterial', 0),
            'equipment': equipment,
        }

        kaisou_materials[cur_ship_id] = {
            'ammo': entry['ammo'],
            'steel': entry['steel'],
            'consumable': consumable,
            'equipment': equipment,
        }

    with open('kaisou_dict.json', 'w', encoding='utf8') as f:
        json.dump(kaisou_data, f, ensure_ascii=False)

    with open('kaisou_materials.json', 'w', encoding='utf8') as f:
        json.dump(kaisou_materials, f, ensure_ascii=False)

    equip_count = sum(1 for v in kaisou_materials.values() if v['equipment'])
    print(f'Exported kaisou_dict.json and kaisou_materials.json: {len(kaisou_materials)} ships ({equip_count} require equipment)')

    # step 3: optional dock.csv -> result.csv export
    name2id = {name: id_ for id_, name in id2name.items()}
    if os.path.exists('dock.csv'):
        dockyard = pd.read_csv('dock.csv')
        with open('result.csv', 'w', encoding='utf8') as f:
            f.write('名称,改装设计图,高速建造资材,开发资材,试制甲板用弹射器,战斗详报,新型航空兵装资材,新型火炮兵装资材,新型兵装资材\n')
            for _, ship_name in enumerate(dockyard['舰名']):
                try:
                    ship = kaisou_data[name2id[ship_name]]
                    f.write('{},{},{},{},{},{},{},{},{}\n'.format(
                        ship['name'],
                        ship['drawing'],
                        ship['buildkit'],
                        ship['devkit'],
                        ship['catapult'],
                        ship['report'],
                        ship['aviation'],
                        ship['hokoheso'],
                        ship['arms'],
                    ))
                except Exception:
                    pass
    else:
        print('dock.csv not found, skipping result.csv export')


if __name__ == '__main__':
    main()
