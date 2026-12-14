/** Run with Node 24+: node tools/check-energy-flow.mjs (no browser or hardware). */
import assert from 'node:assert/strict';
import { buildEnergyModel, buildEnergyGeometry } from '../frontend/src/components/overview/energyModel.ts';
const now = Date.parse('2026-12-09T02:00:00Z');
const ts = new Date(now).toISOString();
function status({solar=1, grid=2, battery=1, ev=0}={}) {
  return {site:{ts,solar_kw:solar,import_kw:grid,export_kw:0,load_kw:solar+grid+battery,charge_kw:0,discharge_kw:battery,ev_kw:ev,time_verified:1},
    systems:[{id:'hybrid',name:'Hybrid',enabled:true,pv_kwp:8,battery:{capacity_kwh:16},poll:{ok:true},reading:{ts,pv_kw:solar,charge_kw:0,discharge_kw:battery,soc:65,time_verified:1}}],
    vehicles:ev?[{id:'car',name:'EV',enabled:true,reading:{ts,charge_kw:ev,charging:1,at_home:1,soc:50,time_verified:1},home_charging:{confirmed:true,source:'power_verified'}}]:[]};
}
const fixture=status({ev:2});let model=buildEnergyModel(fixture,now);
assert.equal(model.live,true);
assert.equal(model.nodes.find(n=>n.kind==='home').power,4,'Home includes EV, not an extra site load');
for(const width of [260,280,320,390,640,1100]){
 const graph=buildEnergyGeometry(model,width);
 assert.ok(graph.width<=width,'Diagram fits its measured container');
 const home=graph.segments.find(s=>s.id==='device:home');
 assert.deepEqual(home.sources,['solar','grid','battery'],'Sources converge into Home');
 for(const box of Object.values(graph.boxes)){
  assert.ok(box.x-box.w/2>=0 && box.x+box.w/2<=graph.width);
  assert.ok(box.y-box.h/2>=0 && box.y+box.h/2<=graph.height);
 }
 const boxes=Object.entries(graph.boxes);
 for(let i=0;i<boxes.length;i++)for(let j=i+1;j<boxes.length;j++){
  const [,a]=boxes[i],[,b]=boxes[j];
  assert.ok(Math.abs(a.x-b.x)>=(a.w+b.w)/2 || Math.abs(a.y-b.y)>=(a.h+b.h)/2,'Device boxes do not overlap');
 }
 for(const segment of graph.segments.filter(s=>s.kind==='ev'&&s.active)){
  for(let i=1;i<segment.points.length;i++)assert.ok(segment.points[i].y>=segment.points[i-1].y,'EV flow never doubles back upward');
 }
}
for(const change of [
 s=>{s.site.ts='2020-01-01T00:00:00Z'},
 s=>{s.systems[0].reading=null},
 s=>{s.systems[0].poll.ok=false},
 s=>{s.systems[0].reading.pv_kw=null},
 s=>{s.site.load_kw=50},
]){const s=status();change(s);const m=buildEnergyModel(s,now);assert.equal(m.live,false);assert.ok(buildEnergyGeometry(m).segments.every(s=>!s.active),'Unreliable readings never animate');}
for(const change of [
 s=>{s.vehicles[0].home_charging.confirmed=false},
 s=>{s.vehicles[0].home_charging.source='plan_assumption'},
 s=>{s.vehicles[0].reading.ts='2020-01-01T00:00:00Z'},
]){const s=status({ev:2});change(s);assert.equal(buildEnergyModel(s,now).nodes.find(n=>n.kind==='ev').live,false,'Unverified EV charging does not animate at home');}
const mg = status({ev:2});
mg.vehicles[0].poll = {ok:true};
mg.vehicles[0].reading.time_verified = 0;
let car = buildEnergyModel(mg,now).nodes.find(n=>n.kind==='ev');
assert.equal(car.status,'Charging at home · reported','A successful receipt-dated MG reply remains visible');
assert.equal(car.power,2);
assert.equal(car.soc,50);
assert.equal(car.live,true,'A fresh reported charge with independent home confirmation animates direction');
mg.vehicles[0].reading.at_home=0;
assert.equal(buildEnergyModel(mg,now).nodes.find(n=>n.kind==='ev').live,true,'Negative GPS cannot negate a confirmed connected session');
mg.site.ev_kw=0;
assert.equal(buildEnergyModel(mg,now).nodes.find(n=>n.kind==='ev').live,true,'Lagging derived EV aggregate cannot freeze confirmed charging');
mg.vehicles[0].reading.charge_kw=null;
let unknown=buildEnergyModel(mg,now);
assert.equal(unknown.nodes.find(n=>n.kind==='ev').live,true);
let arrow=buildEnergyGeometry(unknown).segments.find(s=>s.id==='ev:ev:car');
assert.equal(arrow.active,true);assert.equal(arrow.power,null,'Direction does not invent watts');
mg.vehicles[0].reading.charge_kw=0;
assert.equal(buildEnergyModel(mg,now).nodes.find(n=>n.kind==='ev').live,false,'An explicit zero does not animate');
mg.vehicles[0].reading.charge_kw=2;
mg.vehicles[0].home_charging={confirmed:false,source:'power_mismatch'};
assert.equal(buildEnergyModel(mg,now).nodes.find(n=>n.kind==='ev').live,false);
mg.vehicles[0].home_charging={confirmed:true,source:'gps'};
mg.vehicles[0].reading.charging=0; mg.vehicles[0].reading.plugged_in=1;
assert.equal(buildEnergyModel(mg,now).nodes.find(n=>n.kind==='ev').status,'Plugged in · reported');
mg.vehicles[0].poll.ok=false;
assert.equal(buildEnergyModel(mg,now).nodes.find(n=>n.kind==='ev').status,'Connection needs attention');
mg.vehicles[0].poll.ok=true; mg.vehicles[0].reading.ts='2020-01-01T00:00:00Z';
assert.equal(buildEnergyModel(mg,now).nodes.find(n=>n.kind==='ev').status,'Reading out of date');
mg.vehicles[0].reading=null;
assert.equal(buildEnergyModel(mg,now).nodes.find(n=>n.kind==='ev').status,'Reading unavailable');
const plain=status({solar:0,battery:0});plain.systems[0].pv_kwp=0;plain.systems[0].battery=null;
assert.deepEqual(buildEnergyModel(plain,now).nodes.map(n=>n.kind).sort(),['grid','home']);
const multi=status({solar:2,grid:2,battery:2,ev:2});multi.systems[0].reading.pv_kw=1;multi.systems[0].reading.discharge_kw=1;multi.systems.push({...structuredClone(multi.systems[0]),id:'second'});
assert.equal(buildEnergyModel(multi,now).live,true);
assert.equal(buildEnergyModel(multi,now).nodes.filter(n=>n.kind==='solar').length,2);
multi.vehicles.push({...structuredClone(multi.vehicles[0]),id:'second-ev'});
multi.vehicles[1].reading.charge_kw=1;
multi.site.ev_kw=3;
for(const width of [260,390,1100]){
  const geometry=buildEnergyGeometry(buildEnergyModel(multi,now),width);
  for(const segment of geometry.segments.filter(s=>s.kind==='ev')){
    for(let i=1;i<segment.points.length;i++){
      const a=segment.points[i-1],b=segment.points[i];
      assert.ok(b.y>=a.y,'Shared EV trunk travels downstream');
      for(let step=1;step<20;step++){
        const x=a.x+(b.x-a.x)*step/20,y=a.y+(b.y-a.y)*step/20;
        for(const box of Object.values(geometry.boxes))assert.ok(
          !(x>box.x-box.w/2+.1&&x<box.x+box.w/2-.1&&y>box.y-box.h/2+.1&&y<box.y+box.h/2-.1),
          'EV trunk must not run through another device');
      }
    }
  }
}
console.log('Energy-flow checks passed: source merging, geometry, inclusive home/EV accounting, optional/multiple devices, stale/missing/unverified data.');
