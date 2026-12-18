'use strict';
const test=require('node:test');
const assert=require('node:assert/strict');
const {Chain,EarBend}=require('../desktop-pet/chain');
const {sample,camera,spring}=require('../desktop-pet/rig');
test('chain fixes root, preserves link lengths and delays tip response',()=>{
 const points=[[0,0],[30,0],[60,0],[90,-10],[100,-30],[100,-65]];
 const chain=new Chain(points);
 chain.step(.025,.1);
 assert.equal(chain.bones[0].a,0);
 assert(chain.bones[1].a>chain.bones[4].a);
 assert.equal(chain.bones[5].a,0);
 for(let i=0;i<90;i++)chain.step(.016,.12);
 assert(chain.bones[5].a>.08);
 for(let i=1;i<points.length;i++){
  const prev=chain.bones[i-1],b=chain.bones[i];
  assert(Math.abs(Math.hypot(b.x-prev.x,b.y-prev.y)-Math.hypot(points[i][0]-points[i-1][0],points[i][1]-points[i-1][1]))<1e-6);
 }
 const w=chain.bind(98,-58,22),out=[];
 chain.project(98,-58,w,out,0);
 assert(Math.abs(out[1]+58)>1);
 chain.reset();chain.project(98,-58,w,out,0);assert.deepEqual(out,[98,-58]);
 assert.throws(()=>new Chain([[0,0],[1,1],[NaN,3]]));
});
test('ear roots keep a fixed contact band, with more bend near either tip',()=>{
 for(const sign of [-1,1]){
  const ear=new EarBend([0,0],[sign*60,-80]);
  const project=(u,v=0)=>{
   const x=sign*(60*u+80*v),y=-80*u+60*v;
   const out=[];ear.project(x,y,ear.bind(x,y),out,0);
   return {x:out[0],y:out[1],distance:Math.hypot(out[0]-x,out[1]-y)};
  };
  assert.equal(project(1).distance,0);
  for(const angle of [-.38,-.05,.26,.42]){
   ear.step(.016,sign*angle);
   for(const u of [-.25,0,.1,.27,.31]){
    for(const v of [-.5,0,.5])assert.equal(project(u,v).distance,0);
   }
   const tip=project(1),mid=project(.6);
   assert(tip.distance>1 && tip.distance>mid.distance*2 && mid.distance>0);
   assert.equal(Math.sign(tip.x-sign*60),Math.sign(angle*sign));
   assert(tip.distance<30);
   const a=project(.32),b=project(.3201);
   assert(Math.abs(a.distance-b.distance)<.001);
  }
  ear.reset();assert.equal(project(1).distance,0);
 }
});

test('custom assignments merge layers and ignore missing names',()=>{
 const m={expressions:['smile','frown'],manifest:{expressions:{smile:{tilt:2},frown:{tilt:-2}},emotionMap:{joy:'smile'},motions:{read:{nod:.5}}}};
 const s={actions:{working:'read'},expressions:{happy:'smile'}};
 const state={layers:[{emotion:'happy',intensity:1},{emotion:'joy',intensity:.5},{emotion:'frown',intensity:.5}],activity:'working'};
 let r=sample(m,s,state);
 assert.deepEqual(r.expressions,[{name:'smile',weight:.75},{name:'frown',weight:.25}]);
 assert.equal(r.effects.tilt,1);assert.equal(r.effects.nod,.5);
 assert.equal(sample(m,s,{...state,layers:[{emotion:'unknown',intensity:1}]}).expressions.length,0);
});
test('layered faces respect ordered thresholds, the lead emotion, assignments and previews',()=>{
 const expressions={rest:{frame:0},smile:{frame:1},laugh:{frame:2,earL:4,earR:-5},quiet:{frame:3}};
 const pair=[{emotion:'happy',min:.5},{emotion:'excited',min:.4}];
 const m={kind:'rig',expressions:Object.keys(expressions),manifest:{expressions,
   emotionMap:{happy:'smile',excited:'smile',calm:'quiet'},
   expressionRules:[{expression:'laugh',when:pair},{expression:'quiet',when:[{emotion:'happy',max:.5}]}]}};
 const run=(a,b,s={},extra={})=>sample(m,s,{layers:[{emotion:'happy',intensity:a},{emotion:'excited',intensity:b}],...extra});
 assert.equal(run(0,0).frame,0);
 assert.equal(run(.5,.39).frame,3);
 assert.equal(run(.51,.39).frame,1);
 assert.equal(run(.5,.4).frame,2);
 assert.equal(run(.5,.8).effects.earL,4);
 assert.equal(run(.5,.8).effects.earR,-5);
 assert.equal(run(.9,.4,{expressions:{happy:'quiet'}}).frame,3);
 assert.equal(run(.9,.4,{expressions:{excited:'quiet'}}).frame,1);
 assert.equal(run(.9,.4,{}, {preview:{expression:'rest'}}).frame,0);
 assert.equal(run(0,0,{}, {layers:[...pair.map(c=>({...c,intensity:c.min})),{emotion:'calm',intensity:1}]}).frame,3);
 assert.equal(run(.9,.4,{}, {tap:'tapHead'}).motion,'tapHead');
});

test('camera bounds and damped response remain finite',()=>{
 let m={width:200,height:300,cameras:{bust:{x:80,y:62,width:160,height:122}}};
 assert.equal(camera(m,'bust').width,160);assert.equal(camera(m,'full').height,300);
 const tick=spring();let p;
 for(let i=0;i<150;i++)p=tick(1,.06,35);
 assert(Math.abs(1-p)<1e-6);
});
