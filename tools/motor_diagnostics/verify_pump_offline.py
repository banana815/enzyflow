"""MicroPython fake-bus proof; never constructs machine.UART."""
from enzyflow.motor_web import MotorRPC
class Clock:
    now=0
    def ticks_ms(self):return self.now
    def ticks_diff(self,a,b):return a-b
    def sleep_ms(self,ms):self.now+=ms
class Bus:
    def __init__(self,clock):
        self.clock=clock;self.at=clock.now;self.counts={1:0,2:0,3:0};self.rates={};self.starts=[];self.stops=[]
    def update(self):
        dt=self.clock.now-self.at
        for i in self.rates:self.counts[i]+=self.rates[i]*51200*dt/60000
        self.at=self.clock.now
    def read_pulses(self,i):self.update();return int(round(self.counts[i]))
    def read_driver_flag(self,i,op):return 0
    def _velocity(self,i,rpm):self.update();self.starts.append(i);self.rates[i]=rpm
    def _brake(self,i):self.update();self.stops.append(i);self.rates.pop(i,None)
    def _clear_brake(self,i):pass
clock=Clock();bus=Bus(clock);rpc=MotorRPC(bus,clock,session='pump-offline');seq=0

def call(op,args):
    global seq
    seq+=1
    r=rpc.handle({'id':str(seq),'seq':seq,'session':rpc.session,'op':op,'args':args})
    assert r['ok'],r
    return r
call('configure',{'ids':[1,2,3],'long_id':1,'confirmed':True})
for i in (2,3):call('anchor',{'axis':i,'mm':100,'sign':-1,'lead':4,'confirmed':True})
call('pump_start',{'items':[{'axis':i,'direction':1,'remaining_mm':10} for i in (2,3)],'confirmed':True})
for _ in range(200):
    clock.sleep_ms(300);call('pump_heartbeat',{})
assert bus.starts==[2,3]
assert all(abs(m['volume_ml']-1)<.001 for m in rpc.pump.members)
clock.sleep_ms(1501);rpc.pump.tick()
assert not rpc.pump.active and not bus.rates and bus.stops==[2,3]
print('BOARD_PUMP_FAKE_PASS: each 1mL/min, watchdog stops both, no real UART')

from enzyflow.syringe_pump import AREA_MM2
call('configure',{'ids':[1,2,3],'long_id':1,'confirmed':True})
for i in (2,3):call('anchor',{'axis':i,'mm':100,'sign':-1,'lead':4,'confirmed':True})
items=[{'axis':i,'direction':1,'remaining_mm':10,'flow_ml_min':.75,
        'segments':[{'distance_mm':2000/AREA_MM2,'flow_ml_min':.75}],
        'target_volume_ml':2} for i in (2,3)]
call('pump_start',{'items':items,'confirmed':True})
for _ in range(700):
    clock.sleep_ms(250);call('pump_heartbeat',{})
    if not rpc.pump.active:break
assert rpc.pump.stop_confirmed and rpc.pump.result=='两支注射器均已到达设定行程',rpc.pump.state()
assert abs(sum(m['volume_ml'] for m in rpc.pump.members)-4)<.02
print('BOARD_SETTLE_FAKE_PASS: 4 mL at total 1.5 mL/min, no real UART')
