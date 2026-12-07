'use strict';

const el = id => document.getElementById(id);
const metric = key => el('metric-' + key);
const numberFormat = new Intl.NumberFormat('zh-CN', {maximumFractionDigits: 2});
const format = value => value == null ? '—' : numberFormat.format(value);
const percent = value => value == null ? '—' : format(value * 100) + '%';
const coordinates = point => point ? `(${point[0]}, ${point[1]})` : '—';
const labels = {
  IDLE:'空闲', CREATED:'尚未释放', PENDING:'等待派单', ASSIGNED:'已派单', TO_PICKUP:'前往取笼',
  LOADING:'取笼', TO_DROPOFF:'前往放笼', UNLOADING:'放笼', COMPLETED:'已完成', FAILED:'失败', CANCELLED:'已取消',
  idle:'空闲', move:'行驶', turn:'转向', waiting:'等待', fault:'故障', charge:'充电', replanning:'重规划',
  load:'取笼作业', unload:'放笼作业',
  released:'订单释放', assigned:'派单', unassigned:'退回待派池', load_start:'开始取笼', load_end:'取笼完成',
  unload_start:'开始放笼', completed:'订单完成', turn_start:'开始转向', turn_end:'转向完成', recover:'故障恢复',
  close:'封闭道路', open:'开放道路', blocked:'移动被拦截', deadlock:'等待成环', yield:'主动避让',
  charge_start:'开始充电', charge_end:'充电完成', long_wait:'持续等待', move_delay:'行驶延迟', service_delay:'作业延迟',
  synthetic:'合成实验', external:'外部场景', manual:'手工配置',
  omni:'全向', diff:'差速', mixed:'混合', configured:'车辆表配置',
};
const experiments = {
  demo: '../data/results/demo/replay.json',
  comparison: '../data/results/benchmark/comparison.json',
};
let experiment = null;
let frameIndex = 0;
let animation = null;
let pendingLoad = 0;
let mapTransform = null;
let mapBackground = null;
let mapView = {zoom: 1, x: .5, y: .5};
let pointerDrag = null;
let preventClick = false;
let chartData = null;
let timelineByTask = new Map();
let taskById = new Map();
let zoneCoordinates = new Map();
let chargerStations = {};
let blockedCoordinates = new Set();
let closureTimeline = new Map();
let vehicleIndex = new Map();
let initialFleet = [];
let selectedPath = [];
let heatFrames = new Map();
let selectedVehicle = '';
let selectedTask = '';
let fleetSeries = [];
let containsReservations = false;
const packing = 'packed-vehicles/le-v1';
const bytesPerVehicle = 12;

function status(message, error = false) {
  el('status').textContent = message;
  el('status').classList.toggle('error', error);
}

function scaleCanvas(canvas) {
  const bounds = canvas.getBoundingClientRect();
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  const width = Math.round(bounds.width * dpr);
  const height = Math.round(bounds.height * dpr);
  if (canvas.width !== width || canvas.height !== height) {
    canvas.width = width;
    canvas.height = height;
  }
  return [canvas.getContext('2d'), width, height];
}

function readPoint(point) {
  return Array.isArray(point) && point.length === 2 && point.every(Number.isInteger);
}

function checkReplay(data) {
  if (!data || data.schema !== 'sf-agv-nexus/2' || !data.map || !data.metrics || !Array.isArray(data.tasks)
      || !Array.isArray(data.frames) || !Number.isInteger(data.duration) || data.duration < 0
      || data.frames.length !== data.duration + 1) {
    throw new Error('轨迹不符合 sf-agv-nexus/2 回放格式');
  }
  const {width, height} = data.map;
  if (!Number.isInteger(width) || !Number.isInteger(height) || width < 1 || height < 1) {
    throw new Error('地图尺寸无效');
  }
  const packed = data.vehicle_encoding === packing;
  if (data.vehicle_encoding != null && !packed) throw new Error('轨迹的车辆编码不受支持');
  if (packed && (!Array.isArray(data.fleet) || !Array.isArray(data.vehicle_phases)
      || !Array.isArray(data.vehicle_motions) || data.fleet.some(vehicle => typeof vehicle?.id !== 'string'))) {
    throw new Error('紧凑轨迹缺少车队或状态表');
  }
  const encodedLength = packed ? data.fleet.length * bytesPerVehicle / 3 * 4 : 0;
  for (const [index, frame] of data.frames.entries()) {
    if (!frame || frame.tick !== index
        || (packed ? typeof frame.vehicles !== 'string' || frame.vehicles.length !== encodedLength : !Array.isArray(frame.vehicles))
        || !Array.isArray(frame.events) || !frame.metrics) {
      throw new Error(`第 ${index} 帧缺少时间、车辆、事件或指标`);
    }
    if (packed) continue;
    for (const vehicle of frame.vehicles) {
      if (!vehicle || typeof vehicle.id !== 'string' || !readPoint(vehicle.pos)) {
        throw new Error(`第 ${index} 帧车辆坐标无效`);
      }
    }
  }
}

function vehicleSamples(data, frame) {
  if (data.vehicle_encoding !== packing) return frame.vehicles;
  const raw = atob(frame.vehicles);
  return new DataView(Uint8Array.from(raw, char => char.charCodeAt(0)).buffer);
}

function vehicleSample(data, samples, index) {
  if (data.vehicle_encoding !== packing) return samples[index];
  if (index == null) return undefined;
  const offset = index * bytesPerVehicle;
  const flags = samples.getUint16(offset + 4, true);
  const task = samples.getUint16(offset + 6, true);
  return {
    ...data.fleet[index], pos: [samples.getUint16(offset, true), samples.getUint16(offset + 2, true)],
    heading: flags & 3, loaded: Boolean(flags & 4), phase: data.vehicle_phases[(flags >> 3) & 15],
    motion: data.vehicle_motions[(flags >> 7) & 15], task: task ? data.tasks[task - 1]?.id : null,
    soc: samples.getUint32(offset + 8, true) / 1_000_000,
  };
}

function frameVehicles(data, frame) {
  if (data.vehicle_encoding !== packing) return frame.vehicles;
  const samples = vehicleSamples(data, frame);
  return data.fleet.map((_, index) => vehicleSample(data, samples, index));
}

function vehiclePosition(frame, id) {
  if (experiment.vehicle_encoding !== packing) return frame.vehicles.find(vehicle => vehicle.id === id)?.pos;
  const offset = vehicleIndex.get(id) * bytesPerVehicle;
  const bytes = atob(frame.vehicles.slice(offset / 3 * 4, (offset + 6) / 3 * 4));
  return [bytes.charCodeAt(0) + 256 * bytes.charCodeAt(1), bytes.charCodeAt(2) + 256 * bytes.charCodeAt(3)];
}

function detail(container, items, placeholder = '等待选择') {
  if (!items.length) {
    const text = document.createElement('p');
    text.textContent = placeholder;
    container.replaceChildren(text);
    return;
  }
  const rows = document.createElement('dl');
  for (const [term, value] of items) {
    const name = document.createElement('dt');
    const content = document.createElement('dd');
    name.textContent = term;
    content.textContent = value ?? '—';
    rows.append(name, content);
  }
  container.replaceChildren(rows);
}

function loadReplay(data) {
  checkReplay(data);
  const initial = frameVehicles(data, data.frames[0]);
  stop();
  experiment = data;
  frameIndex = 0;
  initialFleet = initial;
  vehicleIndex = new Map(initial.map((vehicle, index) => [vehicle.id, index]));
  selectedVehicle = '';
  selectedTask = '';
  selectedPath = [];
  heatFrames = new Map();
  el('task').value = '';
  el('map-cell').hidden = true;
  el('timeline').max = String(data.frames.length - 1);
  el('vehicle').replaceChildren(new Option('选择车辆', ''), ...initial.map(vehicle =>
    new Option(`${vehicle.id} · ${labels[vehicle.kind] || vehicle.kind}`, vehicle.id)));
  el('task-list').replaceChildren(...data.tasks.map(task => new Option(task.id, task.id)));
  el('scenario-name').textContent = [
    data.scenario, labels[data.source] || data.source, data.metrics.algorithm?.toUpperCase(),
  ].filter(Boolean).join(' · ');
  const {map} = data;
  const blocked = map.blocked || [];
  el('map-size').textContent = [
    map.id, `${map.width} × ${map.height} 格`, `${initial.length} 台车`,
    `${format(blocked.length)} 障碍格 (${percent(blocked.length / (map.width * map.height))})`,
  ].filter(Boolean).join(' · ');
  mapView = {zoom: 1, x: .5, y: .5};
  mapBackground = null;
  taskById = new Map(data.tasks.map(task => [task.id, task]));
  zoneCoordinates = new Map();
  blockedCoordinates = new Set(blocked.map(String));
  for (const [type, points] of Object.entries({取笼: map.pickups, 放笼: map.dropoffs, 发运卡位: map.cards})) {
    for (const [key, point] of Object.entries(points || {})) {
      const card = type === '放笼' ? map.card_for_drop?.[key] : null;
      addZone(point, `${type} ${key}${card ? ' · 卡位 ' + card : ''}`);
    }
  }
  const chargerNames = data.map_labels?.charger_ids || {};
  chargerStations = Object.fromEntries(Object.entries(chargerNames).map(([key, name]) => [name, key.split(',').map(Number)]));
  for (const point of map.chargers || []) addZone(point, ['充电位', chargerNames[String(point)]].filter(Boolean).join(' '));
  for (const [station, queue] of Object.entries(map.charger_queues || {})) {
    for (const [index, point] of queue.entries()) addZone(point, `${chargerNames[station] || coordinates(station.split(','))} 等候格 ${index + 1}`);
  }
  for (const [station, exits] of Object.entries(map.charger_exits || {})) {
    for (const point of exits) addZone(point, `${chargerNames[station] || coordinates(station.split(','))} 充电退出格`);
  }
  timelineByTask = new Map();
  closureTimeline = new Map();
  containsReservations = data.frames.some(frame => frame.traffic?.reservations && Object.keys(frame.traffic.reservations).length);
  el('reservations').disabled = !containsReservations;
  el('reservations').parentElement.title = containsReservations ? '显示选中车辆后续的规划预约' : '当前轨迹未导出预约';
  for (const frame of data.frames) {
    for (const event of frame.events) {
      if (['close', 'open'].includes(event.kind) && readPoint(event.pos)) {
        const key = String(event.pos);
        if (!closureTimeline.has(key)) closureTimeline.set(key, []);
        closureTimeline.get(key).push(event);
      }
      if (!event.task) continue;
      if (!timelineByTask.has(event.task)) timelineByTask.set(event.task, []);
      timelineByTask.get(event.task).push(event);
    }
  }
  chartData = buildChart(data.frames);
  const m = data.metrics;
  for (const [id, value] of [['window-start', m.window_start], ['window-end', m.window_end]]) {
    const button = el(id);
    button.hidden = !Number.isInteger(value) || (m.window_start === 0 && m.window_end === data.duration);
    button.onclick = () => { stop(); seek(value); };
    button.title = `${value} 秒`;
  }
  detail(el('summary'), [
    ['场景结果', resultStatus(m)],
    ['独立验收', m.independent_validation == null ? '见独立报告' : (m.independent_validation ? '通过' : '未通过')],
    ['计量时间', m.window_start == null ? '—' : `${m.window_start} < t ≤ ${m.window_end} 秒`],
    ['计量窗完成 / 目标', m.window_completed == null || m.target_window_completed == null ? '—' :
      `${format(m.window_completed)} / ${format(m.target_window_completed)} 笼`],
    ['计量起点 / 终点积压', m.window_open_backlog == null || m.window_close_backlog == null ? '—' :
      `${format(m.window_open_backlog)} / ${format(m.window_close_backlog)} 笼`],
    ['全部按时完成率', percent(m.on_time_rate ?? (m.total_tasks > 0 ? m.on_time / m.total_tasks : null))],
    ['任务总历时', m.makespan_seconds == null ? '—' : `${m.makespan_seconds} 秒`],
    ['总行驶距离', m.distance_m == null ? '—' : `${format(m.distance_m)} 米`], ['空载距离占比', percent(m.empty_ratio)],
    ['车队购置', m.purchase_yuan == null ? '—' : `¥${format(m.purchase_yuan)}`],
    ['计入周期运营成本', m.operating_yuan == null ? '—' : `¥${format(m.operating_yuan)}`],
    ['运行耗电', m.energy_kwh == null ? '—' : `${format(m.energy_kwh)} 千瓦时`],
    ['决策耗时 P95', m.decision_p95_ms == null ? '—' : `${format(m.decision_p95_ms)} 毫秒`],
    ['单步最大决策耗时', m.decision_max_ms == null ? '—' : `${format(m.decision_max_ms)} 毫秒`],
  ].filter(([, value]) => value !== '—'));
  status(`已载入回放 · 逐秒仿真位置 · ${format(data.tasks.length)} 笼`);
  render();
}

function addZone(point, zone) {
  const key = String(point);
  const zones = zoneCoordinates.get(key) || [];
  zones.push(zone);
  zoneCoordinates.set(key, zones);
}

function resultStatus(metrics) {
  if (['PASS', 'FAIL', 'BLOCKED'].includes(metrics.status)) return metrics.status;
  return metrics.target_met == null ? '—' : (metrics.target_met ? 'PASS' : 'FAIL');
}

function render() {
  if (!experiment) return;
  const frame = experiment.frames[frameIndex];
  const m = experiment.metrics;
  el('timeline').value = frameIndex;
  el('time').value = `${frame.tick} / ${experiment.duration} 秒`;
  metric('completed').value = format(frame.metrics.completed);
  metric('backlog').value = format(frame.metrics.backlog);
  metric('rejected').value = format(frame.metrics.rejected);
  metric('deadlocks').value = format(frame.metrics.deadlocks);
  metric('collisions').value = format(m.collisions ?? m.collision_count);
  const windowDuration = m.window_end - m.window_start;
  metric('throughput').value = format(m.window_throughput_per_hour ??
    (m.window_completed != null && windowDuration > 0 ? m.window_completed * 3600 / windowDuration : null));
  const vehicles = frameVehicles(experiment, frame);
  const index = vehicleIndex.get(selectedVehicle);
  const vehicle = experiment.vehicle_encoding === packing ? vehicles[index] : vehicles.find(item => item.id === selectedVehicle);
  const initial = initialFleet[index];
  const wait = vehicle && frame.traffic?.wait_for?.[vehicle.id];
  const reservations = frame.traffic?.reservations?.[selectedVehicle] || [];
  el('locate-vehicle').disabled = !vehicle;
  detail(el('vehicle-detail'), vehicle ? [
    ['位置', coordinates(vehicle.pos)], ['车型 / 朝向', `${labels[vehicle.kind]} / ${['东', '南', '西', '北'][vehicle.heading] || '—'}`],
    ['初始位置 / 电量', `${coordinates(initial?.pos)} / ${percent(initial?.soc)}`],
    ['业务阶段', labels[vehicle.phase] || vehicle.phase], ['运动状态', vehicle.motion === 'blocked' ? '阻塞' : (labels[vehicle.motion] || vehicle.motion)],
    ['载荷', vehicle.loaded ? '已载笼' : '空载'], ['电量', percent(vehicle.soc)],
    ['当前订单', vehicle.task || '—'], ['等待车辆', wait || '—'],
    ...(containsReservations ? [['未来预约', reservations.length ? `${reservations.length} 个动作至 ${reservations.at(-1).end} 秒` : '本帧无预约']] : []),
  ] : []);
  const task = taskById.get(selectedTask);
  const taskHistory = timelineByTask.get(selectedTask) || [];
  let last = null;
  for (const event of taskHistory) {
    if (event.tick > frame.tick) break;
    last = event;
  }
  detail(el('task-detail'), task ? [
    ['工序状态', last ? (labels[last.kind] || last.kind) : (frame.tick < task.release ? '尚未释放' : '等待派单')],
    ['取笼位置', stationDetail(task.pickup_id, task.pickup)], ['放笼位置', stationDetail(task.dropoff_id, task.dropoff)],
    ['释放 / 截止', `${task.release} / ${task.deadline} 秒`],
    ...(task.priority != null ? [['优先级', task.raw_priority ?? task.priority]] : []),
    ...(task.flow ? [['流向', task.flow]] : []),
    ...(task.departure != null ? [['发车', `${task.departure} 秒`]] : []),
    ...(task.latest != null ? [['附加时限', `${task.latest} 秒`]] : []),
    ...(task.arrival_batch ? [['到达批次', task.arrival_batch]] : []),
    ...(task.departure_batch ? [['发车批次', task.departure_batch]] : []),
    ['最近记录', last ? `${last.tick} 秒 · ${last.vehicle || '—'}` : '—'],
  ] : [], selectedTask ? '未找到订单' : '等待选择');
  el('task-events').replaceChildren(...taskHistory.filter(event => event.tick <= frame.tick).map(event => {
    const item = document.createElement('li');
    item.textContent = [event.tick + ' 秒', labels[event.kind] || event.kind, event.vehicle].filter(Boolean).join(' · ');
    return item;
  }));
  const events = frame.events.map(event => {
    const entry = document.createElement('li');
    const head = document.createElement('strong');
    head.textContent = labels[event.kind] || event.kind;
    entry.append(head, document.createTextNode(' ' + [event.vehicle, event.task, event.pos ? coordinates(event.pos) : null,
      event.cycle?.join(' → '), event.seconds ? `${event.seconds} 秒` : null].filter(Boolean).join(' · ')));
    return entry;
  });
  if (!events.length) {
    const entry = document.createElement('li');
    entry.textContent = '本帧无新事件';
    events.push(entry);
  }
  el('events').replaceChildren(...events);
  drawMap(frame, vehicles);
  drawChart();
}

function stationDetail(id, point) {
  const zones = zoneCoordinates.get(String(point));
  return [...(zones || (id ? [id] : [])), coordinates(point)].join(' · ');
}

function drawMap(frame, vehicles) {
  const canvas = el('map');
  const [ctx, width, height] = scaleCanvas(canvas);
  const grid = experiment.map;
  const inset = 13 * Math.min(2, window.devicePixelRatio || 1);
  const fitted = Math.min((width - 2 * inset) / grid.width, (height - 2 * inset) / grid.height);
  const unit = fitted * mapView.zoom;
  if (!(unit > 0)) return;
  const centered = (extent, size, relative) => extent <= size - 2 * inset ? (size - extent) / 2 :
    Math.max(size - extent - inset, Math.min(inset, size / 2 - relative * extent));
  const left = centered(grid.width * unit, width, mapView.x);
  const top = centered(grid.height * unit, height, mapView.y);
  const pos = ([x, y]) => [left + (x + .5) * unit, top + (y + .5) * unit];
  mapTransform = {unit, left, top, width, height};
  el('map-zoom').value = `${format(mapView.zoom)}×`;
  el('map-minus').disabled = mapView.zoom === 1;
  el('map-plus').disabled = mapView.zoom === 16;
  if (!mapBackground) {
    const base = document.createElement('canvas');
    base.width = grid.width;
    base.height = grid.height;
    const background = base.getContext('2d');
    background.fillStyle = '#17231f';
    background.fillRect(0, 0, grid.width, grid.height);
    function fillTiles(points, color) {
      background.fillStyle = color;
      for (const point of points) if (readPoint(point)) background.fillRect(...point, 1, 1);
    }
    fillTiles(grid.blocked || [], '#48534d');
    fillTiles(Object.values(grid.cards || {}), '#a6774e');
    fillTiles(Object.values(grid.pickups || {}), '#3869d1');
    fillTiles(Object.values(grid.dropoffs || {}), '#278363');
    fillTiles(grid.chargers || [], '#8762b2');
    fillTiles(Object.values(grid.charger_queues || {}).flat(), '#57466d');
    mapBackground = base;
  }
  ctx.fillStyle = '#101513';
  ctx.fillRect(0, 0, width, height);
  ctx.imageSmoothingEnabled = false;
  ctx.drawImage(mapBackground, left, top, grid.width * unit, grid.height * unit);
  if (unit > 10) {
    ctx.strokeStyle = '#293a31';
    ctx.lineWidth = 1;
    ctx.beginPath();
    for (let x = Math.max(0, Math.ceil(-left / unit)); x <= grid.width && left + x * unit <= width; x++) {
      ctx.moveTo(left + x * unit, top);
      ctx.lineTo(left + x * unit, top + grid.height * unit);
    }
    for (let y = Math.max(0, Math.ceil(-top / unit)); y <= grid.height && top + y * unit <= height; y++) {
      ctx.moveTo(left, top + y * unit);
      ctx.lineTo(left + grid.width * unit, top + y * unit);
    }
    ctx.stroke();
  }
  if (unit > 24) {
    ctx.fillStyle = '#e1f2e9';
    ctx.textAlign = 'center';
    ctx.font = `${Math.min(16, unit * .28)}px sans-serif`;
    for (const stations of [grid.pickups, grid.dropoffs, grid.cards, chargerStations]) {
      for (const [name, point] of Object.entries(stations || {})) {
        const [x, y] = pos(point);
        if (x >= 0 && x <= width && y >= 0 && y <= height) ctx.fillText(name, x, y + unit * .12);
      }
    }
    ctx.textAlign = 'start';
  }
  for (const events of closureTimeline.values()) {
    const event = events.findLast(item => item.tick <= frame.tick);
    if (event?.kind !== 'close') continue;
    const [x, y] = pos(event.pos);
    ctx.fillStyle = '#8d4539';
    ctx.fillRect(x - unit / 2, y - unit / 2, unit, unit);
  }
  if (el('heat').checked) {
    const heat = new Map();
    const from = Math.max(0, frameIndex - 29);
    for (const i of heatFrames.keys()) if (i < from || i > frameIndex) heatFrames.delete(i);
    for (let i = from; i <= frameIndex; i++) {
      if (!heatFrames.has(i)) {
        const samples = i === frameIndex ? vehicles : frameVehicles(experiment, experiment.frames[i]);
        heatFrames.set(i, samples.filter(v => v.motion === 'waiting' || v.motion === 'blocked').map(v => String(v.pos)));
      }
      for (const key of heatFrames.get(i)) heat.set(key, (heat.get(key) || 0) + 1);
    }
    for (const [key, count] of heat) {
      const [x, y] = pos(key.split(',').map(Number));
      ctx.fillStyle = `rgba(255,150,63,${Math.min(.7, count * .07)})`;
      ctx.fillRect(x - unit / 2, y - unit / 2, unit, unit);
    }
  }
  const trackedTask = taskById.get(selectedTask);
  if (trackedTask) {
    ctx.strokeStyle = '#d7ee89';
    ctx.lineWidth = 2;
    for (const point of [trackedTask.pickup, trackedTask.dropoff]) {
      if (!readPoint(point)) continue;
      const [x, y] = pos(point);
      ctx.strokeRect(x - unit / 2, y - unit / 2, unit, unit);
    }
  }
  const blocker = frame.traffic?.wait_for?.[selectedVehicle];
  if (blocker) {
    const blocked = vehicles.find(vehicle => vehicle.id === selectedVehicle);
    const blocking = vehicles.find(vehicle => vehicle.id === blocker);
    if (blocked && blocking) {
      ctx.strokeStyle = '#ff9679';
      ctx.lineWidth = 2;
      ctx.setLineDash([4, 3]);
      ctx.beginPath();
      ctx.moveTo(...pos(blocked.pos));
      ctx.lineTo(...pos(blocking.pos));
      ctx.stroke();
      ctx.setLineDash([]);
    }
  }
  if (selectedVehicle && el('paths').checked) {
    ctx.strokeStyle = '#e0f489b0';
    ctx.lineWidth = Math.max(1, Math.min(unit * .22, 3));
    ctx.beginPath();
    for (const [index, sample] of selectedPath.entries()) {
      if (sample.tick > frame.tick) break;
      const point = pos(sample.position);
      if (index) ctx.lineTo(...point);
      else ctx.moveTo(...point);
    }
    ctx.stroke();
  }
  if (selectedVehicle && el('reservations').checked) {
    const reservations = frame.traffic?.reservations?.[selectedVehicle] || [];
    if (reservations.length) {
      ctx.strokeStyle = '#ce90fa';
      ctx.fillStyle = '#ce90fa';
      ctx.lineWidth = Math.max(1, Math.min(unit * .2, 3));
      ctx.setLineDash([4, 4]);
      for (const action of reservations) {
        if (!readPoint(action.origin) || !readPoint(action.destination)) continue;
        ctx.beginPath();
        if (String(action.origin) === String(action.destination)) {
          ctx.arc(...pos(action.origin), Math.max(unit * .34, 3), 0, 2 * Math.PI);
        } else {
          ctx.moveTo(...pos(action.origin));
          ctx.lineTo(...pos(action.destination));
        }
        ctx.stroke();
      }
      ctx.setLineDash([]);
    }
  }
  ctx.strokeStyle = '#ff9679';
  ctx.lineWidth = 2;
  for (const event of frame.events) {
    if (!['blocked','fault','close'].includes(event.kind) || !readPoint(event.pos)) continue;
    const point = pos(event.pos);
    ctx.beginPath();
    ctx.arc(...point, Math.max(unit * .50, 4), 0, 2 * Math.PI);
    ctx.stroke();
  }
  if (el('starts').checked && frame.tick > 0) {
    ctx.strokeStyle = '#cbd0c2';
    ctx.lineWidth = 1;
    const size = Math.max(2, Math.min(unit * .34, 14));
    for (const vehicle of initialFleet) {
      const [x, y] = pos(vehicle.pos);
      ctx.strokeRect(x - size, y - size, 2 * size, 2 * size);
    }
  }
  for (const vehicle of vehicles) {
    const [x, y] = pos(vehicle.pos);
    const size = Math.max(1.2, Math.min(unit * .32, 18));
    if (x < -size || x > width + size || y < -size || y > height + size) continue;
    ctx.fillStyle = vehicle.motion === 'fault' ? '#ff886d' : (vehicle.loaded ? '#ffcf70' : (vehicle.kind === 'diff' ? '#65cbff' : '#cbe869'));
    ctx.beginPath();
    ctx.arc(x, y, size, 0, 2 * Math.PI);
    ctx.fill();
    if (size >= 4 && Number.isInteger(vehicle.heading)) {
      const angle = vehicle.heading * Math.PI / 2;
      ctx.strokeStyle = '#17200d';
      ctx.lineWidth = Math.min(2, size * .25);
      ctx.beginPath();
      ctx.moveTo(x, y);
      ctx.lineTo(x + Math.cos(angle) * size * .84, y + Math.sin(angle) * size * .84);
      ctx.stroke();
    }
    if (vehicle.id === selectedVehicle) {
      ctx.strokeStyle = '#f4f9dd';
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.arc(x, y, size + 3, 0, 2 * Math.PI);
      ctx.stroke();
      ctx.font = 'bold 13px sans-serif';
      ctx.fillStyle = '#f4f9dd';
      ctx.fillText(vehicle.id, x + size + 6, y + 4);
    }
  }
}

function buildChart(frames) {
  const interval = Math.max(1, Math.ceil(frames.length / 80));
  const records = [];
  let previous = frames[0].metrics.completed || 0;
  for (let tick = interval; tick < frames.length + interval - 1; tick += interval) {
    const frame = frames[Math.min(tick, frames.length - 1)];
    const completed = frame.metrics.completed || 0;
    records.push({tick:frame.tick, backlog:frame.metrics.backlog || 0, completed:completed - previous});
    previous = completed;
  }
  return {records, interval};
}

function drawChart() {
  const [ctx, width, height] = scaleCanvas(el('chart'));
  const {records, interval} = chartData;
  if (!records.length) return;
  ctx.clearRect(0, 0, width, height);
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  const left = 41 * dpr, top = 31 * dpr;
  const plotWidth = width - left - 14 * dpr, plotHeight = height - top - 29 * dpr;
  const max = Math.max(1, ...records.map(row => Math.max(row.backlog, row.completed)));
  const duration = Math.max(1, experiment.duration);
  const xFor = tick => left + tick / duration * plotWidth;
  const yFor = value => top + (1 - value / max) * plotHeight;
  const {window_start: start, window_end: end} = experiment.metrics;
  if (Number.isFinite(start) && Number.isFinite(end) && (start > 0 || end < experiment.duration)) {
    ctx.fillStyle = '#283321';
    ctx.fillRect(xFor(start), top, xFor(end) - xFor(start), plotHeight);
  }
  ctx.font = `${11 * dpr}px sans-serif`;
  ctx.textBaseline = 'middle';
  ctx.textAlign = 'right';
  for (const value of new Set([0, Math.round(max / 2), max])) {
    const y = yFor(value);
    ctx.fillStyle = '#a4b0a7';
    ctx.fillText(format(value), left - 6 * dpr, y);
    ctx.strokeStyle = '#3d5146';
    ctx.beginPath();
    ctx.moveTo(left, y);
    ctx.lineTo(left + plotWidth, y);
    ctx.stroke();
  }
  for (const [key, color, name, labelX] of [
    ['backlog','#89bfff','积压',left], ['completed','#cbe869',`每段完成 · ${interval} 秒`,left + 65 * dpr],
  ]) {
    ctx.textAlign = 'left';
    ctx.fillStyle = color;
    ctx.fillText(name, labelX, 14 * dpr);
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.5 * dpr;
    ctx.beginPath();
    for (const [i, record] of records.entries()) {
      ctx[i ? 'lineTo' : 'moveTo'](xFor(record.tick), yFor(record[key]));
    }
    ctx.stroke();
  }
  ctx.strokeStyle = '#f4f5e9';
  ctx.setLineDash([3 * dpr, 3 * dpr]);
  ctx.beginPath();
  ctx.moveTo(xFor(frameIndex), top);
  ctx.lineTo(xFor(frameIndex), top + plotHeight);
  ctx.stroke();
  ctx.setLineDash([]);
  ctx.fillStyle = '#a4b0a7';
  ctx.fillText('0 秒', left, height - 11 * dpr);
  ctx.textAlign = 'right';
  ctx.fillText(`${experiment.duration} 秒`, left + plotWidth, height - 11 * dpr);
}

function renderComparison(rows) {
  if (!Array.isArray(rows) || !rows.length || !rows.every(row => row && typeof row === 'object' && 'fleet' in row)) {
    throw new Error('请选择批量实验导出的 comparison.json');
  }
  const sources = [...new Set(rows.map(row => labels[row.source] || row.source || '来源未标注'))];
  el('comparison-label').textContent = `${sources.join(' / ')} · ${rows.length} 组运行`;
  const buckets = new Map();
  for (const row of rows) {
    if (!Number.isFinite(row.fleet) || !Number.isFinite(row.window_throughput_per_hour)) continue;
    const label = row.kind_mix || 'configured';
    if (!buckets.has(label)) buckets.set(label, new Map());
    const sizes = buckets.get(label);
    if (!sizes.has(row.fleet)) sizes.set(row.fleet, []);
    sizes.get(row.fleet).push(row.window_throughput_per_hour);
  }
  fleetSeries = [...buckets].map(([label, byFleet]) => ({label, points: [...byFleet].sort(([a], [b]) => a - b)
    .map(([fleet, values]) => [fleet, values.reduce((total, value) => total + value, 0) / values.length])}));
  el('fleet-graph').hidden = !fleetSeries.length;
  drawFleetChart();
  el('comparison-body').replaceChildren(...rows.map(row => {
    const record = document.createElement('tr');
    for (const value of [row.scenario, row.fleet, labels[row.kind_mix] || row.kind_mix || `${row.omni || 0} 全向/${row.diff || 0} 差速`,
      [row.algorithm?.toUpperCase(), row.ablation].filter(Boolean).join(' / '), format(row.window_completed),
      percent(row.on_time_rate), format(row.purchase_yuan), format(row.operating_yuan), resultStatus(row, row.source)]) {
      const cell = document.createElement('td');
      cell.textContent = value ?? '—';
      record.append(cell);
    }
    return record;
  }));
}

function drawFleetChart() {
  if (!fleetSeries.length) return;
  const [ctx, width, height] = scaleCanvas(el('fleet-chart'));
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  const left = 52 * dpr, top = 32 * dpr, right = width - 24 * dpr, bottom = height - 29 * dpr;
  if (right <= left || bottom <= top) return;
  const fleets = [...new Set(fleetSeries.flatMap(series => series.points.map(([fleet]) => fleet)))].sort((a, b) => a - b);
  const maxY = Math.max(1, ...fleetSeries.flatMap(series => series.points.map(([, amount]) => amount)));
  const xFor = fleet => left + (fleets.length === 1 ? .5 : (fleet - fleets[0]) / (fleets.at(-1) - fleets[0])) * (right - left);
  const yFor = amount => bottom - amount / maxY * (bottom - top);
  ctx.clearRect(0, 0, width, height);
  ctx.font = `${11 * dpr}px sans-serif`;
  ctx.textBaseline = 'middle';
  ctx.textAlign = 'right';
  for (const amount of [0, maxY / 2, maxY]) {
    const y = yFor(amount);
    ctx.fillStyle = '#a4b0a7';
    ctx.fillText(format(amount), left - 5 * dpr, y);
    ctx.strokeStyle = '#3d5146';
    ctx.beginPath();
    ctx.moveTo(left, y);
    ctx.lineTo(right, y);
    ctx.stroke();
  }
  ctx.textAlign = 'center';
  ctx.fillStyle = '#a4b0a7';
  for (const fleet of fleets) ctx.fillText(`${fleet} 台`, xFor(fleet), height - 12 * dpr);
  fleetSeries.forEach(({label, points}, index) => {
    const color = ['#b8e668', '#89bfff', '#ffad7d', '#e0b8ff'][index % 4];
    ctx.fillStyle = color;
    ctx.textAlign = 'left';
    ctx.fillText(labels[label] || label, left + 85 * dpr * index, 14 * dpr);
    ctx.strokeStyle = color;
    ctx.lineWidth = 2 * dpr;
    ctx.beginPath();
    points.forEach(([fleet, amount], i) => ctx[i ? 'lineTo' : 'moveTo'](xFor(fleet), yFor(amount)));
    ctx.stroke();
    points.forEach(([fleet, amount]) => {
      ctx.beginPath();
      ctx.arc(xFor(fleet), yFor(amount), 3 * dpr, 0, 2 * Math.PI);
      ctx.fill();
    });
  });
}

async function loadFromUrl(url, loader) {
  const id = ++pendingLoad;
  status('读取实验结果…');
  try {
    const response = await fetch(url);
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    if (id !== pendingLoad) return;
    loader(data);
    if (loader === renderComparison) status('已载入批量实验结果');
  } catch (error) {
    if (id !== pendingLoad) return;
    status(location.protocol === 'file:' ? '本地打开时请使用“导入本地回放”或“导入对照 JSON”' : `读取失败 · ${error.message}`, true);
  }
}

async function loadFromFile(input, loader) {
  const file = input.files[0];
  input.value = '';
  if (!file) return;
  const id = ++pendingLoad;
  status(`读取 ${file.name}…`);
  try {
    const data = JSON.parse(await file.text());
    if (id !== pendingLoad) return;
    loader(data);
    if (loader === renderComparison) status('已载入批量实验结果');
  } catch (error) {
    if (id !== pendingLoad) return;
    status(`读取失败 · ${error.message}`, true);
  }
}

function seek(index) {
  if (!experiment) return;
  frameIndex = Math.min(experiment.frames.length - 1, Math.max(0, index));
  render();
}

function stop() {
  if (animation) clearInterval(animation);
  animation = null;
  el('play').textContent = '▶ 播放';
}

function play() {
  if (!experiment) return;
  if (experiment.duration === 0) return;
  if (frameIndex >= experiment.frames.length - 1) seek(0);
  stop();
  const speed = Number(el('speed').value);
  el('play').textContent = 'Ⅱ 暂停';
  animation = setInterval(() => {
    seek(frameIndex + 1);
    if (frameIndex >= experiment.frames.length - 1) stop();
  }, 1000 / speed);
}

function selectVehicle(id) {
  el('vehicle').value = selectedVehicle = id;
  selectedPath = [];
  if (!id) return;
  let previous;
  for (const frame of experiment.frames) {
    const position = vehiclePosition(frame, id);
    if (!position || (position[0] === previous?.[0] && position[1] === previous?.[1])) continue;
    selectedPath.push({tick: frame.tick, position});
    previous = position;
  }
}

function redrawMap() {
  if (!experiment) return;
  const frame = experiment.frames[frameIndex];
  drawMap(frame, frameVehicles(experiment, frame));
}

function setZoom(zoom, anchor) {
  if (!mapTransform) return;
  const {unit, left, top, width, height} = mapTransform;
  const {width: columns, height: rows} = experiment.map;
  const oldZoom = mapView.zoom;
  mapView.zoom = Math.min(16, Math.max(1, zoom));
  if (anchor) {
    const [x, y] = anchor;
    const adjusted = unit * mapView.zoom / oldZoom;
    mapView.x = ((x - left) / unit + (width / 2 - x) / adjusted) / columns;
    mapView.y = ((y - top) / unit + (height / 2 - y) / adjusted) / rows;
  }
  redrawMap();
}

const canvas = el('map');
function canvasPoint(event) {
  const rect = canvas.getBoundingClientRect();
  return [(event.clientX - rect.left) * canvas.width / rect.width, (event.clientY - rect.top) * canvas.height / rect.height];
}

function mapCell(event) {
  const {unit, left, top} = mapTransform;
  const [x, y] = canvasPoint(event);
  return [Math.floor((x - left) / unit), Math.floor((y - top) / unit)];
}

function mapCellLabel(point) {
  const [x, y] = point;
  const {width, height} = experiment.map;
  if (x < 0 || x >= width || y < 0 || y >= height) return '';
  const key = String(point);
  const zones = zoneCoordinates.get(key) || [];
  return [coordinates(point), ...zones, blockedCoordinates.has(key) ? '障碍格' : ''].filter(Boolean).join(' · ');
}

function panMap(x, y) {
  const {unit, left, top, width, height} = mapTransform;
  mapView.x = (width / 2 - left - x) / (experiment.map.width * unit);
  mapView.y = (height / 2 - top - y) / (experiment.map.height * unit);
  redrawMap();
}

el('load-demo').onclick = () => loadFromUrl(experiments.demo, loadReplay);
el('load-comparison').onclick = () => loadFromUrl(experiments.comparison, renderComparison);
el('file').onchange = event => loadFromFile(event.currentTarget, loadReplay);
el('comparison-file').onchange = event => loadFromFile(event.currentTarget, renderComparison);
el('play').onclick = () => animation ? stop() : play();
el('previous').onclick = () => { stop(); seek(frameIndex - 1); };
el('next').onclick = () => { stop(); seek(frameIndex + 1); };
el('timeline').oninput = event => { stop(); seek(Number(event.target.value)); };
el('speed').onchange = () => { if (animation) play(); };
el('paths').onchange = render;
el('starts').onchange = render;
el('reservations').onchange = render;
el('heat').onchange = render;
el('vehicle').onchange = event => { selectVehicle(event.target.value); render(); };
el('task').oninput = event => { selectedTask = event.target.value.trim(); render(); };
el('map-minus').onclick = () => setZoom(mapView.zoom / 1.5);
el('map-plus').onclick = () => setZoom(mapView.zoom * 1.5);
el('map-fit').onclick = () => {
  mapView = {zoom: 1, x: .5, y: .5};
  redrawMap();
};
el('locate-vehicle').onclick = () => {
  if (!selectedVehicle) return;
  const [x, y] = vehiclePosition(experiment.frames[frameIndex], selectedVehicle);
  mapView.x = (x + .5) / experiment.map.width;
  mapView.y = (y + .5) / experiment.map.height;
  setZoom(Math.max(3, mapView.zoom));
};
canvas.addEventListener('wheel', event => {
  if (!mapTransform || !event.ctrlKey) return;
  event.preventDefault();
  setZoom(mapView.zoom * (event.deltaY < 0 ? 1.25 : .8), canvasPoint(event));
}, {passive: false});
canvas.onkeydown = event => {
  const offset = {ArrowLeft: [48, 0], ArrowRight: [-48, 0], ArrowUp: [0, 48], ArrowDown: [0, -48]}[event.key];
  if (!mapTransform || !offset) return;
  event.preventDefault();
  panMap(...offset);
};
canvas.onpointerdown = event => {
  if (!mapTransform || event.button !== 0) return;
  const [x, y] = canvasPoint(event);
  pointerDrag = {x, y, moved: false};
  preventClick = false;
  canvas.setPointerCapture(event.pointerId);
};
canvas.onpointerup = canvas.onpointercancel = () => {
  preventClick = pointerDrag?.moved || false;
  pointerDrag = null;
  canvas.classList.remove('dragging');
};
canvas.onpointermove = event => {
  if (!mapTransform) return;
  if (pointerDrag) {
    const [x, y] = canvasPoint(event);
    const dx = x - pointerDrag.x;
    const dy = y - pointerDrag.y;
    if (!pointerDrag.moved && Math.hypot(dx, dy) < 4) return;
    pointerDrag = {x, y, moved: true};
    canvas.classList.add('dragging');
    panMap(dx, dy);
  }
  const hint = el('map-cell');
  hint.value = mapCellLabel(mapCell(event));
  hint.hidden = !hint.value;
};
canvas.onpointerleave = () => { el('map-cell').hidden = true; };
canvas.onclick = event => {
  if (!experiment || !mapTransform) return;
  if (preventClick) {
    preventClick = false;
    return;
  }
  const click = mapCell(event);
  const frame = experiment.frames[frameIndex];
  const vehicle = frameVehicles(experiment, frame).find(item => item.pos[0] === click[0] && item.pos[1] === click[1]);
  if (vehicle) {
    selectVehicle(vehicle.id);
    if (vehicle.task) el('task').value = selectedTask = vehicle.task;
    render();
  } else {
    const label = mapCellLabel(click);
    if (label) status(label);
  }
};
el('export').onclick = () => {
  if (!experiment) return;
  const url = URL.createObjectURL(new Blob([JSON.stringify(experiment.metrics, null, 2)], {type:'application/json'}));
  const download = document.createElement('a');
  download.href = url;
  download.download = 'sf-agv-nexus-metrics.json';
  download.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
};
new ResizeObserver(() => render()).observe(canvas.parentElement);
new ResizeObserver(drawFleetChart).observe(el('fleet-graph'));
if (location.protocol !== 'file:') loadFromUrl(experiments.demo, loadReplay);
