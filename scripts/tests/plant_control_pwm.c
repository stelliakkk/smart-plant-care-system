/* Host-only execution of the real firmware state machine; no physical outputs. */
#include <assert.h>
#include <stdlib.h>
#include <string.h>
#include <stdio.h>
#include "../../edge/esp32s3_plant_edge/components/plant_control/plant_control.c"

static char last_result[24], last_reason[96];
static void capture_ack(const char *json) {
    cJSON *data=cJSON_Parse(json);
    snprintf(last_result,sizeof(last_result),"%s",cJSON_GetObjectItem(data,"result")->valuestring);
    snprintf(last_reason,sizeof(last_reason),"%s",cJSON_GetObjectItem(data,"reason")->valuestring);
    cJSON_Delete(data);
}
static unsigned counter;
static void receive_command(const char *action,int actuator,int duty,int duration) {
    char json[512],id[33];
    snprintf(id,sizeof(id),"%032x",++counter);
    snprintf(json,sizeof(json),"{\"command_id\":\"%s\",\"boot_id\":\"%s\","
        "\"actuator\":\"%s\",\"action\":\"%s\",\"source\":\"manual\","
        "\"duration_ms\":%d,\"deadline_uptime_ms\":%lld,\"duty_percent\":%d}",
        id,boot_id,names[actuator],action,duration,(long long)now_ms()+15000,duty);
    plant_control_receive(json,strlen(json),false);
}
static void process_one(void) {
    command_t command;
    assert(xQueueReceive(queue,&command,0)==pdTRUE);
    apply(&command);
}
static void set_duty(int actuator,int duty) {
    receive_command("set_duty",actuator,duty,0);
    process_one();
}
int main(void) {
    assert(plant_control_init(capture_ack)==ESP_OK);
    plant_control_connection(true);
    for(int i=0;i<4;i++)assert(!outputs[i] && duty_outputs[i]==0);
    // Idle configuration never energizes an output; every channel is independent.
    for(int i=0;i<4;i++) {
        set_duty(i,30+i*10);
        assert(!strcmp(last_result,"done"));
        assert(duty_settings[i]==30+i*10 && !outputs[i] && duty_outputs[i]==0);
        assert(hw_calls[i]==0);
    }
    receive_command("on",0,0,2000);process_one();
    assert(outputs[0] && duty_outputs[0]==30);
    int64_t deadline=stop_at[0];
    char active[33];strcpy(active,active_ids[0]);
    clock_us+=500000;
    set_duty(0,65);
    assert(outputs[0] && hw_duty[0]==65 && duty_outputs[0]==65);
    assert(stop_at[0]==deadline && !strcmp(active,active_ids[0]));
    receive_command("on",1,0,1000);process_one();
    assert(!strcmp(last_reason,"pump_interlock") && !outputs[1]);
    clock_us=deadline*1000;
    if(stop_at[0] && now_ms()>=stop_at[0])stop(0,"duration_elapsed");
    assert(!outputs[0] && hw_duty[0]==0);
    // Stop takes priority over queued configuration and blocks older work.
    receive_command("set_duty",0,75,0);
    receive_command("off",0,0,0);
    process_priority_stops();process_one();
    assert(!strcmp(last_reason,"superseded_by_stop") && duty_settings[0]==65);
    receive_command("set_duty",0,0,0);
    receive_command("set_duty",0,101,0);
    command_t invalid;
    assert(xQueueReceive(queue,&invalid,0)!=pdTRUE);
    // Manual adjustment cancels automatic mode without switching off a running lamp.
    automatic_modes[3]=true;
    assert(output(3,true)==ESP_OK);outputs[3]=true;
    set_duty(3,25);
    assert(!automatic_modes[3] && outputs[3] && duty_outputs[3]==25);
    stop(3,"test");
    // Local automatic light uses the saved setting, including without MQTT.
    automatic_modes[3]=true;
    plant_control_connection(false);
    plant_control_light_sample(50);
    low_since=now_ms()-11000;
    automatic_light();
    assert(outputs[3] && duty_outputs[3]==25);
    plant_control_connection(true);atomic_store(&stop_requested,false);
    // Driver failure triggers shutdown rather than silently reporting success.
    fail_driver=true;
    set_duty(3,35);
    assert(!strcmp(last_reason,"duty_apply_failed") && pending_stop[3]);
    fail_driver=false;assert(stop(3,"retry"));
    fail_commit=true;
    set_duty(2,80);
    assert(!strcmp(last_reason,"duty_save_failed") && duty_settings[2]==50);
    fail_commit=false;
    // Simulate reboot: init reloads persisted settings but never starts outputs.
    vQueueDelete(queue);queue=NULL;
    memset(outputs,0,sizeof(outputs));memset(duty_outputs,0,sizeof(duty_outputs));
    memset(duty_settings,1,sizeof(duty_settings));
    assert(plant_control_init(capture_ack)==ESP_OK);
    assert(duty_settings[0]==65 && duty_settings[3]==35);
    for(int i=0;i<4;i++)assert(!outputs[i] && duty_outputs[i]==0);
    cJSON *status=cJSON_CreateObject();plant_control_status(status);
    assert(cJSON_IsTrue(cJSON_GetObjectItem(status,"pwm_ready")));
    assert(cJSON_GetObjectItem(cJSON_GetObjectItem(status,"duty_settings"),"grow_light")->valueint==35);
    cJSON_Delete(status);vQueueDelete(queue);
    puts("PASS: real plant_control.c parser/idle/live adjustment/deadline/interlock/priority-stop/auto light/failure/reboot/status (host shims; no hardware)");
}
