"""Run with Linux/WSL Python + cc; compile real firmware against host-only shims."""
from pathlib import Path
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SHIM = r'''
#pragma once
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <stdlib.h>
#include <string.h>
typedef int esp_err_t;
#define ESP_OK 0
#define ESP_ERR_NO_MEM 1
#define pdTRUE 1
#define pdPASS 1
#define pdMS_TO_TICKS(x) (x)
typedef int portMUX_TYPE;
#define portMUX_INITIALIZER_UNLOCKED 0
#define portENTER_CRITICAL(x) ((void)(x))
#define portEXIT_CRITICAL(x) ((void)(x))
static size_t strlcpy(char *dst,const char *src,size_t n){size_t len=strlen(src);if(n){size_t k=len<n-1?len:n-1;memcpy(dst,src,k);dst[k]=0;}return len;}
typedef struct {size_t size,count,head,tail,capacity;char *data;} *QueueHandle_t;
static QueueHandle_t xQueueCreate(size_t count,size_t size){QueueHandle_t q=calloc(1,sizeof(*q));q->size=size;q->capacity=count;q->data=calloc(count,size);return q;}
static int xQueueSend(QueueHandle_t q,const void *data,int ticks){(void)ticks;if(q->count==q->capacity)return 0;memcpy(q->data+q->tail*q->size,data,q->size);q->tail=(q->tail+1)%q->capacity;q->count++;return 1;}
static int xQueueReceive(QueueHandle_t q,void *data,int ticks){(void)ticks;if(!q->count)return 0;memcpy(data,q->data+q->head*q->size,q->size);q->head=(q->head+1)%q->capacity;q->count--;return 1;}
static void vQueueDelete(QueueHandle_t q){free(q->data);free(q);}
static int xTaskCreate(void (*f)(void*),const char*n,int stack,void*arg,int priority,void*handle){(void)f;(void)n;(void)stack;(void)arg;(void)priority;(void)handle;return 1;}
static int64_t clock_us=100000000;
static int64_t esp_timer_get_time(void){return clock_us;}
static uint32_t esp_random(void){return 0x1234abcd;}
static bool wifi_sta_is_connected(void){return true;}
typedef int nvs_handle_t;
#define NVS_READWRITE 1
#define NVS_READONLY 0
static struct {char key[32];uint32_t value;} nv[16];
static int nv_count;
static bool fail_commit,fail_driver;
static esp_err_t nvs_open(const char*n,int mode,nvs_handle_t*h){(void)n;(void)mode;*h=1;return 0;}
static void nvs_close(nvs_handle_t h){(void)h;}
static esp_err_t nvs_commit(nvs_handle_t h){(void)h;return fail_commit?1:0;}
static esp_err_t nvs_set_u32(nvs_handle_t h,const char*k,uint32_t value){(void)h;int i;for(i=0;i<nv_count;i++)if(!strcmp(nv[i].key,k))break;if(i==nv_count)nv_count++;strlcpy(nv[i].key,k,sizeof(nv[i].key));nv[i].value=value;return 0;}
static esp_err_t nvs_get_u32(nvs_handle_t h,const char*k,uint32_t*v){(void)h;for(int i=0;i<nv_count;i++)if(!strcmp(nv[i].key,k)){*v=nv[i].value;return 0;}return 1;}
static esp_err_t nvs_set_u8(nvs_handle_t h,const char*k,uint8_t v){return nvs_set_u32(h,k,v);}
static esp_err_t nvs_get_u8(nvs_handle_t h,const char*k,uint8_t*v){uint32_t value;int err=nvs_get_u32(h,k,&value);if(!err)*v=value;return err;}
static int hw_duty[4],hw_calls[4];
static esp_err_t set_hw(int i,uint8_t duty){hw_calls[i]++;if(fail_driver)return 1;hw_duty[i]=duty;return 0;}
static esp_err_t actuator_pump_set_duty_percent(uint8_t duty){return set_hw(0,duty);}
static esp_err_t saltwater_pump_set_duty_percent(uint8_t duty){return set_hw(1,duty);}
static esp_err_t spray_pump_set_duty_percent(uint8_t duty){return set_hw(2,duty);}
static esp_err_t grow_light_set_duty_percent(uint8_t duty){return set_hw(3,duty);}
'''


def main():
    with tempfile.TemporaryDirectory(prefix='plant-pwm-host-') as folder:
        temporary = Path(folder)
        for name in ('freertos/FreeRTOS.h', 'freertos/queue.h', 'freertos/task.h',
                     'esp_err.h', 'esp_random.h', 'esp_timer.h', 'nvs.h',
                     'actuator_pump.h', 'saltwater_pump.h', 'spray_pump.h',
                     'grow_light.h', 'wifi_sta.h'):
            target = temporary / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text('#pragma once\n')
        (temporary / 'shim.h').write_text(SHIM)
        component = ROOT / 'edge/esp32s3_plant_edge'
        cjson = component / 'managed_components/espressif__cjson/cJSON'
        binary = temporary / 'check'
        subprocess.run(['cc', '-std=c11', '-Wall', '-Wextra', '-Werror', '-Wno-unused-function',
                        '-include', str(temporary / 'shim.h'), '-I', str(temporary),
                        '-I', str(component / 'components/plant_control/include'), '-I', str(cjson),
                        str(ROOT / 'scripts/tests/plant_control_pwm.c'), str(cjson / 'cJSON.c'),
                        '-lm', '-o', str(binary)], check=True)
        subprocess.run([str(binary)], check=True)


if __name__ == '__main__':
    main()
